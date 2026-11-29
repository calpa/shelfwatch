import pytest

from shelfwatch.policy import Decision, Policy, PolicyDenied


def test_only_an_allowlisted_host_on_a_standard_port_may_be_requested():
    policy = Policy(frozenset({"arxiv.org"}))
    assert policy.check_url("https://arxiv.org/abs/2611.01234") == Decision(
        True, "egress.allowlisted", "arxiv.org"
    )
    assert policy.check_url("http://arxiv.org/pdf/2611.01234", ["151.101.3.42"]).allowed
    refused = [
        ("https://export.arxiv.org/api/query", (), "egress.host_not_allowlisted"),
        ("https://arxiv.org.evil.example/abs", (), "egress.host_not_allowlisted"),
        ("https://arxiv.org:8443/x", (), "egress.port"),
        ("ftp://arxiv.org/x", (), "url.scheme"),
        ("file:///etc/passwd", (), "url.scheme"),
        ("gopher://arxiv.org/", (), "url.scheme"),
        ("https://" + "user:pass" + "@arxiv.org/", (), "url.userinfo"),
        ("https://arxiv.org:bad/", (), "url.malformed"),
        ("https://[::1", (), "url.malformed"),
        ("https:///no-host", (), "url.no_host"),
    ]
    for url, ips, rule in refused:
        decision = policy.check_url(url, ips)
        assert not decision.allowed and decision.rule == rule, (url, decision)


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.5",
        "192.168.1.1",
        "172.16.0.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "::1",
        "fd00::1",
        "fe80::1",
        "::ffff:127.0.0.1",
    ],
)
def test_a_private_or_special_address_is_refused_even_on_an_allowlisted_host(address):
    policy = Policy(frozenset({"arxiv.org"}))
    decision = policy.check_url("https://arxiv.org/latest/meta-data", [address])
    assert decision == Decision(False, "egress.private_address", f"arxiv.org resolves to {address}")


def test_loopback_is_allowed_in_mock_mode_only():
    mock = Policy(frozenset(), allow_loopback=True)
    assert mock.check_url("http://127.0.0.1:8765/arxiv/api/query").allowed
    assert mock.check_url("http://localhost:8765/x", ["127.0.0.1", "::1"]).allowed
    assert mock.check_url("http://localhost:8765/x", ["10.0.0.5"]).rule == "egress.private_address"
    assert mock.check_url("https://arxiv.org/x").rule == "egress.host_not_allowlisted"
    live = Policy(frozenset({"arxiv.org"}))
    assert live.check_url("http://127.0.0.1:8765/x").rule == "egress.host_not_allowlisted"


def test_a_new_file_goes_into_a_named_folder_with_its_extension(tmp_path):
    policy = Policy(frozenset())
    assert policy.check_write(tmp_path, "notes/arxiv-2611.01234.md").allowed
    assert policy.check_write(tmp_path, "entries/arxiv-2611.01234.json").allowed
    assert policy.check_write(tmp_path, "pdfs/arxiv-2611.01234.pdf").allowed
    assert policy.check_write(tmp_path, "quarantine/3b1f.json").allowed
    refused = [
        ("notes/x.txt", "path.extension"),
        ("scripts/x.md", "path.folder"),
        ("notes/../x.md", "path.dot_segment"),
        ("pdfs/../../entries/x.json", "path.dot_segment"),
        ("notes/./x.md", "path.dot_segment"),
        ("/etc/passwd", "path.dot_segment"),
        ("notes//x.md", "path.dot_segment"),
        ("notes/.hidden.md", "path.hidden"),
        ("notes/sub/x.md", "path.depth"),
        ("notes/x.md ", "path.name"),
        ("notes/x.md.", "path.name"),
        ("notes/x y.md", "path.name"),
        ("notes\\x.md", "path.not_relative"),
        ("", "path.not_relative"),
    ]
    for relative, rule in refused:
        decision = policy.check_write(tmp_path, relative)
        assert not decision.allowed and decision.rule == rule, (relative, decision)


def test_a_symbolic_link_on_the_way_is_refused(tmp_path):
    library = tmp_path / "library"
    library.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (library / "notes").symlink_to(outside, target_is_directory=True)
    assert Policy(frozenset()).check_write(library, "notes/x.md") == Decision(
        False, "path.symlink", "a symbolic link on the way"
    )
    assert not list(outside.iterdir())


def test_exactly_three_derived_files_may_be_replaced(tmp_path):
    policy = Policy(frozenset())
    for name in ("index.json", "deadlines.yaml", "deadlines.ics"):
        assert policy.check_write(tmp_path, name, derived=True).allowed
    for relative in ("notes/index.json", "library.sqlite", "index.json.bak"):
        assert policy.check_write(tmp_path, relative, derived=True).rule == "path.not_derived"
    assert policy.check_write(tmp_path, "index.json").rule == "path.depth"


def test_a_remembered_triage_answer_may_be_replaced_and_no_other_record(tmp_path):
    policy = Policy(frozenset())
    remembered = "triage/arxiv-2611.00002-0123456789ab.json"
    assert policy.check_write(tmp_path, remembered, derived=True).allowed
    assert policy.check_write(tmp_path, remembered).allowed  # and created like any record
    for relative in (
        "triage/0123456789abcdef01234567.json",  # a cache of another kind, create-only
        "triage/arxiv-2611.00002.json",
        "entries/paper-0123456789ab.json",
        "notes/paper-0123456789ab.json",
    ):
        assert policy.check_write(tmp_path, relative, derived=True).rule == "path.not_derived"


def test_policy_denied_carries_the_decision():
    decision = Decision(False, "egress.host_not_allowlisted", "evil.example")
    error = PolicyDenied(decision)
    assert error.decision is decision
    assert str(error) == "deny: egress.host_not_allowlisted (evil.example)"


def test_a_remembered_answer_whose_key_holds_an_underscore_has_a_name(tmp_path):
    """A DOI with an underscore made a file key the rule refused, and that stopped the run."""
    policy = Policy(frozenset())
    assert policy.check_write(
        tmp_path, "triage/doi-10.1000-xyz_1-0123456789ab.json", derived=True
    ).allowed
