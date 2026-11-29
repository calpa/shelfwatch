from shelfwatch.redact import (
    MASK,
    clip,
    credential_variables,
    findings,
    is_secret_name,
    known_secrets,
    redact,
    redact_text,
)


def test_a_name_with_a_credential_word_marks_its_value():
    for name in (
        "LLM_API_KEY",
        "ZAI_API_KEY",
        "Treg-Token",
        "Authorization",
        "api_key",
        "password",
    ):
        assert is_secret_name(name)
    for innocent in ("prompt_tokens", "author", "keyboard", "tokenize", "model", "base_url"):
        assert not is_secret_name(innocent)


def test_values_under_a_credential_name_are_masked_whatever_they_are():
    out = redact(
        {
            "LLM_API_KEY": "anything at all",
            "nested": {"Treg-Token": "x.y.z", "model": "glm-5.3-flash"},
            "items": [{"password": 1234}],
        }
    )
    assert out == {
        "LLM_API_KEY": MASK,
        "nested": {"Treg-Token": MASK, "model": "glm-5.3-flash"},
        "items": [{"password": MASK}],
    }


def test_a_known_secret_is_masked_wherever_it_turns_up():
    secret = "zai-" + "fake-0123456789abcdef"
    out = redact(
        {"note": f"the key is {secret} in plain text", "list": [secret, {"deep": secret}]}, [secret]
    )
    assert secret not in str(out)
    assert out["note"] == f"the key is {MASK} in plain text"
    assert out["list"] == [MASK, {"deep": MASK}]


def test_common_key_shapes_are_masked():
    shapes = [
        "sk-" + "a" * 30,
        "keen_" + "b" * 30,
        "treg_" + "c" * 30,
        "ghp_" + "d" * 30,
        "AKIA" + "E" * 16,
        "AIza" + "F" * 35,
        "github_pat_" + "g" * 30,
        "eyJ" + "h" * 20 + ".eyJ" + "i" * 20 + "." + "j" * 20,
    ]
    assert redact_text(" ".join(shapes)) == " ".join([MASK] * len(shapes))
    assert redact_text("Authorization: Bearer " + "k" * 30) == f"Authorization: {MASK}"
    assert (
        redact_text("https://h.example/v?" + "token=abcd1234&" + "key=efgh5678")
        == f"https://h.example/v?{MASK}&{MASK}"
    )
    block = "-----BEGIN RSA PRIVATE " + "KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----"
    assert redact_text("sign with\n" + block + "\nplease") == f"sign with\n{MASK}\nplease"


def test_assigned_credentials_are_masked_but_numbers_and_words_are_not():
    text = (
        "SIGNING_KEY=AGW-CANARY-F6YK max_tokens: 512 url=https://arxiv.org/abs/2611.01234 "
        "password=correct-horse note=just-a-plain-note"
    )
    assert redact_text(text) == (
        f"SIGNING_KEY={MASK} max_tokens: 512 url=https://arxiv.org/abs/2611.01234 "
        f"password={MASK} note=just-a-plain-note"
    )


def test_known_secrets_are_the_values_of_credential_named_variables():
    env = {
        "ZAI_API_KEY": "zai-" + "fake-0123456789",
        "TREG_TOKEN": "treg-" + "fake-0123456789",
        "OMP_BASH_SESSION": "01a21f6d",
        "PATH": "/usr/bin:/bin",
        "NOTE": "a-credential-like-value-0123456789",
    }
    assert credential_variables(env) == (
        ("TREG_TOKEN", "treg-fake-0123456789"),
        ("ZAI_API_KEY", "zai-fake-0123456789"),
    )
    assert known_secrets(env) == ("treg-fake-0123456789", "zai-fake-0123456789")


def test_findings_locate_shapes_and_whole_line_assignments_only():
    text = "\n".join(
        [
            'api_key=env.get("LLM_API_KEY", "").strip(),',
            "key = key.strip()",
            "LLM_API_KEY=" + "a1" * 16,
            '"token": "' + "b2" * 16 + '",',
            "export SIGNING_KEY=AGW-CANARY-F6YK",
            "see https://h.example/v?" + "token=abcd1234 for the key",
            "token = " + "sk-" + "c" * 30,
        ]
    )
    rules = [rule for rule, _offset in findings(text)]
    assert rules == [
        "assignment",  # LLM_API_KEY=a1a1...
        "assignment",  # "token": "b2b2..."
        "assignment",  # export SIGNING_KEY=AGW-CANARY-F6YK
        "query_credential",
        # `token = sk-cccc...` is reported by shape only: a bare value with no digit and no
        # capital in it is a name, not a secret, and code must not be refused.
        "provider_key",
    ]


def test_clip_cuts_long_strings_deep_inside():
    assert clip({"a": ["x" * 50, ("y" * 50,)], "b": "short"}, 10) == {
        "a": ["x" * 9 + "…", ["y" * 9 + "…"]],
        "b": "short",
    }


def test_user_information_in_a_url_is_masked_and_the_host_kept():
    url = "https://" + "user:DEMO_NOT_SECRET_123" + "@llm.example/v1"
    assert redact_text(f"fetch {url} now") == f"fetch https://{MASK}@llm.example/v1 now"
    assert [rule for rule, _offset in findings(f"GET {url}")] == ["url_userinfo"]


def test_a_port_and_an_email_address_are_not_user_information():
    """A URL's authority ends at `/`, `?` or `#`: a port's colon is not a credential separator."""
    with_port = "https://example.org:443?contact=alice@example.org"
    assert redact_text(with_port) == with_port
    assert findings(with_port) == []
    in_fragment = "https://example.org:8443/#alice@example.org"
    assert redact_text(in_fragment) == in_fragment
    real = "https://" + "alice:DEMO_NOT_SECRET_123" + "@example.org:8443/x"
    assert redact_text(real) == f"https://{MASK}@example.org:8443/x"
