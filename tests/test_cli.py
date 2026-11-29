import json

import pytest

from shelfwatch.cli import main
from shelfwatch.config import ConfigError, Settings
from shelfwatch.control import STOP_FILE
from shelfwatch.trace import Trace


def test_version_is_printed(capsys):
    try:
        main(["--version"])
    except SystemExit as exc:
        assert exc.code == 0
    assert capsys.readouterr().out.startswith("shelf ")


def test_doctor_defaults_to_mock_mode(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["doctor"], environ={}) == 0
    out = capsys.readouterr().out
    assert "mode          mock" in out
    assert "dashboard" not in out  # nothing is promised that is not there


def test_doctor_refuses_to_start_on_unsafe_settings(tmp_path, capsys):
    assert main(["doctor"], environ={"RUN_MAX_LLM_CALLS": "0"}) == 1
    assert "RUN_MAX_LLM_CALLS" in capsys.readouterr().out


def test_doctor_never_prints_a_credential_that_came_in_the_endpoint_url(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    sentinel = "DEMO_NOT_SECRET_123"
    in_userinfo = "https://" + f"user:{sentinel}" + "@llm.example/v1"
    in_query = "https://llm.example/v1?" + "api-key=" + sentinel
    live = {
        "AGENT_MODE": "live",
        "LLM_MODEL": "demo",
        "LLM_API_KEY": sentinel,
        "LLM_PRICE_IN_USD_PER_MTOK": "0.15",
        "LLM_PRICE_OUT_USD_PER_MTOK": "0.50",
    }
    for base_url in (in_userinfo, in_query):
        assert main(["doctor"], environ={**live, "LLM_BASE_URL": base_url}) == 1
        out = capsys.readouterr().out
        assert "LLM_API_KEY" in out
        assert sentinel not in out
    assert main(["doctor"], environ={**live, "LLM_BASE_URL": "https://llm.example/v1"}) == 0
    out = capsys.readouterr().out
    assert "demo at https://llm.example" in out  # where it is, not its path
    assert sentinel not in out


def test_doctor_shows_the_total_limit_and_the_report_point(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["doctor"], environ={}) == 0
    out = capsys.readouterr().out
    assert "total limit   $5.00, report at $3.00" in out
    assert f"trace dir     {tmp_path / 'traces'}" in out


def test_tools_lists_every_tool_with_its_guard(capsys):
    assert main(["tools"], environ={}) == 0
    out = capsys.readouterr().out
    assert "fetch.get  [read]" in out
    assert "library.write_new  [write_create]" in out
    assert out.count("  guard  ") >= 5


def whole_trace(path) -> None:
    trace = Trace(path, "run-1")
    trace.append("system", "run.started", mode="mock")
    trace.append("system", "run.finished", outcome="completed")
    trace.close()


def test_verify_trace_reports_whole_broken_and_cut_chains(tmp_path, capsys):
    path = tmp_path / "t.jsonl"
    whole_trace(path)
    assert main(["verify-trace", str(path)], environ={}) == 0
    assert "OK          2 events" in capsys.readouterr().out

    path.write_text(path.read_text(encoding="utf-8").replace("mock", "live"), encoding="utf-8")
    assert main(["verify-trace", str(path)], environ={}) == 1
    out = capsys.readouterr().out
    assert "BROKEN" in out and "hash does not match its content" in out

    cut = tmp_path / "cut.jsonl"
    whole_trace(cut)
    first_line = cut.read_text(encoding="utf-8").split("\n")[0]
    cut.write_text(first_line + "\n", encoding="utf-8")
    assert main(["verify-trace", str(cut)], environ={}) == 1
    out = capsys.readouterr().out
    assert "BROKEN" in out and "it was cut, or the run is still going" in out
    assert main(["verify-trace", "--open", str(cut)], environ={}) == 0

    assert main(["verify-trace", str(tmp_path / "missing.jsonl")], environ={}) == 1
    assert "UNREADABLE" in capsys.readouterr().out


def test_stop_writes_the_file_and_resume_clears_it(tmp_path, capsys):
    environ = {"STATE_DIR": str(tmp_path / "state")}
    assert main(["stop", "--reason", "enough for today"], environ=environ) == 0
    stop_file = tmp_path / "state" / STOP_FILE
    assert stop_file.exists() and "enough for today" in stop_file.read_text(encoding="utf-8")
    assert "shelf resume" in capsys.readouterr().out
    assert main(["resume"], environ=environ) == 0
    assert not stop_file.exists()
    assert "Cleared" in capsys.readouterr().out
    assert main(["resume"], environ=environ) == 0
    assert "no STOP file" in capsys.readouterr().out


def test_stop_and_resume_work_while_another_setting_is_invalid(tmp_path, capsys):
    environ = {"STATE_DIR": str(tmp_path / "state"), "TOTAL_BUDGET_USD": "1"}
    with pytest.raises(ConfigError, match="REPORT_SPEND_AT_USD"):
        Settings.load(environ, tmp_path)  # below the report point: the agent will not start
    assert main(["stop"], environ=environ) == 0
    assert (tmp_path / "state" / STOP_FILE).exists()
    capsys.readouterr()
    assert main(["resume"], environ=environ) == 0
    assert not (tmp_path / "state" / STOP_FILE).exists()


def test_spend_prints_the_ledger_against_its_limits(tmp_path, capsys):
    state = tmp_path / "state"
    state.mkdir()
    ledger = {"days": {"2026-11-28": 0.5}, "total_usd": 0.75, "report_due": False}
    (state / "spend.json").write_text(json.dumps(ledger), encoding="utf-8")
    assert main(["spend"], environ={"STATE_DIR": str(state)}) == 0
    out = capsys.readouterr().out
    assert "$0.7500 of $5.00" in out
    assert "today (UTC)   " in out  # the ledger's day is the UTC day, and says so
    assert "report to the owner at       $3.00  (not due)" in out


def test_doctor_says_which_model_a_run_would_use_and_that_mock_calls_none(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    assert main(["doctor"], environ={}) == 0
    assert "model         mock: no model is called, fixed rules answer" in capsys.readouterr().out
    assert main(["doctor"], environ={"AGENT_MODE": "live", "LLM_BACKEND": "opencode"}) == 0
    assert (
        "model         opencode/deepseek-v4.1-flash-free through OpenCode (free, no key)"
        in capsys.readouterr().out
    )
    key = "not" + "-a-real-key"
    own = {
        "AGENT_MODE": "live",
        "LLM_BASE_URL": "https://api.z.ai/api/paas/v4",
        "LLM_MODEL": "glm-5.3-flash",
        "LLM_API_KEY": key,
        "LLM_PRICE_IN_USD_PER_MTOK": "0.15",
        "LLM_PRICE_OUT_USD_PER_MTOK": "0.50",
    }
    assert main(["doctor"], environ=own) == 0
    out = capsys.readouterr().out
    assert "model         glm-5.3-flash at https://api.z.ai" in out  # where it is, not its path
    assert key not in out


@pytest.mark.parametrize(
    "command, stub, said",
    [
        (["run", "--demo"], "shelfwatch.cli.run_sandbox", "complete the run"),
        (["read", "note.html"], "shelfwatch.cli.read_document", "review the document"),
    ],
)
def test_a_configuration_error_inside_a_command_is_printed_with_its_reason(
    tmp_path, monkeypatch, capsys, command, stub, said
):
    """A configuration error inside a run was printed as the exception's type alone, so
    the owner saw `ConfigError` and had to guess the field."""
    monkeypatch.chdir(tmp_path)

    def refused(*args, **options):
        raise ConfigError("profile keywords must be individual words")

    monkeypatch.setattr(stub, refused)
    assert main(command, environ={}) == 1
    assert f"shelf could not {said}: ConfigError: profile keywords must be individual words" in (
        capsys.readouterr().out
    )


def test_spend_reads_the_ledger_while_the_model_is_misconfigured(tmp_path, capsys):
    """`shelf spend` loaded the whole configuration, so a bad model setting stood
    between the owner and the ledger."""
    state = tmp_path / "state"
    state.mkdir()
    ledger = {"days": {"2026-11-28": 0.5}, "total_usd": 0.75, "report_due": False}
    (state / "spend.json").write_text(json.dumps(ledger), encoding="utf-8")
    environ = {
        "STATE_DIR": str(state),
        "AGENT_MODE": "live",
        "LLM_BASE_URL": "https://example.com/?client_secret=x",
    }
    assert main(["spend"], environ=environ) == 0
    out = capsys.readouterr().out
    assert "$0.7500 of $5.00" in out and "client_secret" not in out


def test_a_key_pasted_into_the_cap_field_setting_is_refused_and_not_printed(
    tmp_path, monkeypatch, capsys
):
    """The setting's error repeated the value it was given, and the terminal
    prints errors now, so a key pasted into the wrong setting reached the terminal."""
    monkeypatch.chdir(tmp_path)
    sentinel = "sk-" + "not-a-real-key-" + "0123456789"
    environ = {
        "AGENT_MODE": "live",
        "LLM_BASE_URL": "https://llm.example/v1",
        "LLM_MODEL": "small",
        "LLM_API_KEY": "not" + "-a-real-key",
        "LLM_PRICE_IN_USD_PER_MTOK": "0.10",
        "LLM_PRICE_OUT_USD_PER_MTOK": "0.50",
        "LLM_OUTPUT_CAP_FIELD": sentinel,
    }
    assert main(["doctor"], environ=environ) == 1
    out = capsys.readouterr().out
    assert "LLM_OUTPUT_CAP_FIELD must be one of" in out and "max_tokens" in out
    assert sentinel not in out


def test_an_unreadable_document_is_reported_without_its_name(tmp_path, monkeypatch, capsys):
    """An OS error printed whole carries the path, and a file's name is its owner's."""
    monkeypatch.chdir(tmp_path)

    def refused(*args, **options):
        raise PermissionError(13, "Permission denied", "/somewhere/PRIVATE-NAME.md")

    monkeypatch.setattr("shelfwatch.cli.read_document", refused)
    assert main(["read", "note.html"], environ={}) == 1
    out = capsys.readouterr().out
    assert "shelf could not review the document: PermissionError: Permission denied" in out
    assert "PRIVATE-NAME" not in out
