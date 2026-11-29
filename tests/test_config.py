from pathlib import Path

import pytest

from shelfwatch.config import FREE_MODEL, ConfigError, LLMSettings, Settings, safe_url


def load(env: dict[str, str], cwd) -> Settings:
    return Settings.load(env, cwd)


def test_defaults_are_mock_mode_with_finite_limits(tmp_path):
    settings = load({}, tmp_path)
    assert settings.mode == "mock"
    assert settings.llm is None
    assert settings.budgets.run_usd == pytest.approx(0.50)
    assert settings.budgets.daily_usd == pytest.approx(2.00)
    assert settings.budgets.total_usd == pytest.approx(5.00)
    assert settings.budgets.report_at_usd == pytest.approx(3.00)
    assert settings.trace_dir == (tmp_path / "traces").resolve()
    assert settings.budgets.llm_calls > 0
    assert settings.budgets.fetches > 0
    assert settings.library_root == (tmp_path / "library").resolve()


def test_env_file_is_read_and_the_real_environment_wins(tmp_path):
    (tmp_path / ".env").write_text(
        "# comment\nAGENT_MODE=live\nRUN_BUDGET_USD='1.5'\nDAILY_BUDGET_USD=9\n", encoding="utf-8"
    )
    settings = load({"DAILY_BUDGET_USD": "3", **live_llm()}, tmp_path)
    assert settings.mode == "live"
    assert settings.budgets.run_usd == pytest.approx(1.5)
    assert settings.budgets.daily_usd == pytest.approx(3)


def test_live_mode_needs_an_endpoint_a_model_and_prices(tmp_path):
    with pytest.raises(ConfigError, match="LLM_BASE_URL and LLM_MODEL"):
        load({"AGENT_MODE": "live"}, tmp_path)
    with pytest.raises(ConfigError, match="LLM_PRICE_IN_USD_PER_MTOK"):
        load(
            {"AGENT_MODE": "live", "LLM_BASE_URL": "https://llm.example/v1", "LLM_MODEL": "m"},
            tmp_path,
        )


def test_live_mode_refuses_to_send_a_key_over_plaintext_to_a_remote_host(tmp_path):
    with pytest.raises(ConfigError, match="https"):
        load({"AGENT_MODE": "live", **live_llm(LLM_BASE_URL="http://llm.example/v1")}, tmp_path)
    local = load(
        {"AGENT_MODE": "live", **live_llm(LLM_BASE_URL="http://127.0.0.1:11434/v1")}, tmp_path
    )
    assert local.llm.endpoint == "http://127.0.0.1:11434/v1/chat/completions"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("AGENT_MODE", "yolo"),
        ("RUN_BUDGET_USD", "-1"),
        ("RUN_BUDGET_USD", "lots"),
        ("RUN_MAX_LLM_CALLS", "0"),
        ("RUN_MAX_FETCHES", "-5"),
        ("RUN_MAX_SECONDS", "0"),
    ],
)
def test_unsafe_values_are_refused(tmp_path, name, value):
    with pytest.raises(ConfigError):
        load({name: value}, tmp_path)


def test_library_root_must_be_a_folder_of_its_own(tmp_path):
    with pytest.raises(ConfigError, match="dedicated folder"):
        load({"LIBRARY_ROOT": str(tmp_path)}, tmp_path)
    with pytest.raises(ConfigError, match="dedicated folder"):
        load({"LIBRARY_ROOT": "/"}, tmp_path)
    nested = load({"LIBRARY_ROOT": "out/library"}, tmp_path)
    assert nested.library_root == (tmp_path / "out" / "library").resolve()


def test_the_shipped_template_loads_as_a_dotenv(tmp_path):
    template = (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")
    (tmp_path / ".env").write_text(template, encoding="utf-8")
    settings = Settings.load({}, tmp_path)
    assert settings.mode == "mock"
    assert settings.library_root == (tmp_path / "library").resolve()
    assert settings.state_dir == (tmp_path / "state").resolve()
    assert settings.profile_path == (tmp_path / "profile.toml").resolve()


def test_an_unquoted_value_ends_at_an_inline_comment(tmp_path):
    (tmp_path / ".env").write_text(
        'AGENT_MODE=mock   # mock | live\nRUN_BUDGET_USD=0.75 # dollars\nLLM_API_KEY="a # b"\n',
        encoding="utf-8",
    )
    settings = Settings.load({}, tmp_path)
    assert settings.mode == "mock"
    assert settings.budgets.run_usd == pytest.approx(0.75)
    without_key = {key: value for key, value in live_llm().items() if key != "LLM_API_KEY"}
    live = Settings.load({"AGENT_MODE": "live", **without_key}, tmp_path)
    assert live.llm.api_key == "a # b"


@pytest.mark.parametrize(
    "base_url",
    ["https://[::1", "https://localhost:abc/v1", "https://llm.example:0/v1", "llm.example/v1"],
)
def test_live_mode_refuses_a_malformed_endpoint(tmp_path, base_url):
    with pytest.raises(ConfigError, match="http"):
        Settings.load({"AGENT_MODE": "live", **live_llm(LLM_BASE_URL=base_url)}, tmp_path)


def test_library_root_must_be_a_folder_when_it_exists(tmp_path):
    (tmp_path / "not-a-folder").write_text("x", encoding="utf-8")
    with pytest.raises(ConfigError, match="dedicated folder"):
        Settings.load({"LIBRARY_ROOT": "not-a-folder"}, tmp_path)


def test_endpoint_is_appended_to_the_path_and_keeps_the_query():
    llm = LLMSettings(
        backend="openai",
        model="m",
        base_url="https://llm.example/openai/v1?api-version=2026-01-01",
        price_in_per_mtok=0.1,
        price_out_per_mtok=0.5,
    )
    assert llm.endpoint == "https://llm.example/openai/v1/chat/completions?api-version=2026-01-01"


def test_live_mode_refuses_a_credential_in_the_endpoint_url(tmp_path):
    sentinel = "DEMO_NOT_SECRET_123"
    in_userinfo = "https://" + f"user:{sentinel}" + "@llm.example/v1"
    in_query = "https://llm.example/v1?" + "api-key=" + sentinel
    in_token = "https://llm.example/v1?" + "token=" + sentinel
    unlisted = ("client_secret", "auth", "subscription-key", "X-Amz-Signature")
    in_unlisted = ["https://llm.example/v1?" + name + "=" + sentinel for name in unlisted]
    in_fragment = "https://llm.example/v1#" + "token=" + sentinel
    in_empty_fragment = "https://llm.example/v1#"
    for base_url in (
        in_userinfo,
        in_query,
        in_token,
        *in_unlisted,
        in_fragment,
        in_empty_fragment,
    ):
        with pytest.raises(ConfigError, match="LLM_API_KEY") as refused:
            load({"AGENT_MODE": "live", **live_llm(LLM_BASE_URL=base_url)}, tmp_path)
        assert sentinel not in str(refused.value)
    fine = load(
        {
            "AGENT_MODE": "live",
            **live_llm(LLM_BASE_URL="https://llm.example/v1?api-version=2026-01-01"),
        },
        tmp_path,
    )
    assert fine.llm.endpoint.endswith("/chat/completions?api-version=2026-01-01")


def test_safe_url_drops_credentials_and_keeps_the_rest():
    url = (
        "https://"
        + "user:DEMO_NOT_SECRET_123"
        + "@llm.example:8443/v1?"
        + "api-key=DEMO_NOT_SECRET_123"
        + "&api-version=2026-01-01"
    )
    assert (
        safe_url(url)
        == "https://llm.example:8443/v1?" + "api-key=%5BREDACTED%5D&api-version=2026-01-01"
    )
    assert safe_url("https://[::1") == "[not a valid URL]"
    unmasked_is_gone = "https://llm.example/v1?" + "client_secret=%5BREDACTED%5D"
    assert (
        safe_url("https://llm.example/v1?" + "client_secret=DEMO_NOT_SECRET_123")
        == unmasked_is_gone
    )


def live_llm(**overrides: str) -> dict[str, str]:
    return {
        "LLM_BASE_URL": "https://llm.example/v1",
        "LLM_MODEL": "small-model",
        "LLM_API_KEY": "not" + "-a-real-key",
        "LLM_PRICE_IN_USD_PER_MTOK": "0.10",
        "LLM_PRICE_OUT_USD_PER_MTOK": "0.50",
        **overrides,
    }


def test_the_opencode_backend_needs_no_key_no_endpoint_and_no_price(tmp_path):
    settings = load({"AGENT_MODE": "live", "LLM_BACKEND": "opencode"}, tmp_path)
    llm = settings.llm
    assert llm.backend == "opencode" and llm.model == FREE_MODEL
    assert llm.base_url == "" and llm.api_key == "" and llm.opencode_bin == "opencode"
    assert llm.price_in_per_mtok == 0 and llm.price_out_per_mtok == 0
    assert llm.timeout_s == 120.0


def test_the_backend_is_read_from_the_model_name_when_it_is_not_set(tmp_path):
    free = load({"AGENT_MODE": "live", "LLM_MODEL": FREE_MODEL}, tmp_path)
    assert free.llm.backend == "opencode" and free.llm.model == FREE_MODEL
    priced = load(
        {
            "AGENT_MODE": "live",
            "LLM_MODEL": "opencode/beam",
            "LLM_PRICE_IN_USD_PER_MTOK": "0.10",
            "LLM_PRICE_OUT_USD_PER_MTOK": "0.20",
        },
        tmp_path,
    )
    assert priced.llm.backend == "opencode" and priced.llm.model == "opencode/beam"
    with pytest.raises(ConfigError, match="LLM_BASE_URL and LLM_MODEL"):
        load({"AGENT_MODE": "live", "LLM_MODEL": "some-model"}, tmp_path)


def test_the_opencode_backend_refuses_an_endpoint_and_an_unknown_backend_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="leave LLM_BASE_URL empty"):
        load(
            {
                "AGENT_MODE": "live",
                "LLM_BACKEND": "opencode",
                "LLM_BASE_URL": "https://llm.example/v1",
            },
            tmp_path,
        )
    with pytest.raises(ConfigError, match="LLM_BACKEND must be one of"):
        load({"AGENT_MODE": "live", "LLM_BACKEND": "ollama"}, tmp_path)


def test_live_mode_with_nothing_configured_names_the_two_ways(tmp_path):
    with pytest.raises(ConfigError, match="LLM_BACKEND=opencode for the free model"):
        load({"AGENT_MODE": "live"}, tmp_path)


@pytest.mark.parametrize("value", ["0", "nan", "soon"])
def test_the_model_timeout_must_be_a_positive_finite_number(tmp_path, value):
    with pytest.raises(ConfigError, match="LLM_TIMEOUT_S"):
        load({"AGENT_MODE": "live", "LLM_BACKEND": "opencode", "LLM_TIMEOUT_S": value}, tmp_path)


def test_the_output_cap_is_sent_under_one_of_two_names(tmp_path):
    """The cap was always sent as `max_tokens`. The owner now names the field the
    endpoint takes; any other name is refused, since the agent could not charge for a cap
    the endpoint never saw."""

    settings = load({"AGENT_MODE": "live", **live_llm()}, tmp_path)
    assert settings.llm.output_cap_field == "max_tokens"
    settings = load(
        {"AGENT_MODE": "live", **live_llm(LLM_OUTPUT_CAP_FIELD="max_completion_tokens")},
        tmp_path,
    )
    assert settings.llm.output_cap_field == "max_completion_tokens"
    with pytest.raises(ConfigError, match="LLM_OUTPUT_CAP_FIELD must be one of"):
        load(
            {"AGENT_MODE": "live", **live_llm(LLM_OUTPUT_CAP_FIELD="max_output_tokens")},
            tmp_path,
        )


def test_a_setting_that_does_not_parse_is_named_by_its_field_and_its_range_not_its_value(
    tmp_path,
):
    """The error said what was written: a value pasted into the wrong field, a key among
    them, went to the terminal from `shelf doctor`."""
    sentinel = "hush-hush-7f3a9c0d"
    cases = (
        ({"DAILY_BUDGET_USD": sentinel}, "DAILY_BUDGET_USD must be a number"),
        ({"RUN_MAX_LLM_CALLS": sentinel}, "RUN_MAX_LLM_CALLS must be a whole number"),
        ({"AGENT_MODE": sentinel}, "AGENT_MODE must be one of"),
        ({"REPORT_SPEND_AT_USD": "-1"}, "REPORT_SPEND_AT_USD must be at least 0.0"),
        ({"RUN_BUDGET_USD": "nan"}, "RUN_BUDGET_USD must be a finite number"),
    )
    for env, said in cases:
        with pytest.raises(ConfigError) as refused:
            load(env, tmp_path)
        assert str(refused.value).startswith(said), str(refused.value)
        assert all(value not in str(refused.value) for value in env.values())
