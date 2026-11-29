import asyncio
from pathlib import Path

from scripts.replay_demo import evidence, main
from shelfwatch.config import Settings
from shelfwatch.demo import PROFILE, transport
from shelfwatch.pipeline import execute
from shelfwatch.trace import verify

REPO = Path(__file__).resolve().parents[1]


def test_replay_ignores_incompatible_local_dotenv(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("TOTAL_BUDGET_USD=1\nREPORT_SPEND_AT_USD=2\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["replay", str(REPO / "traces" / "judge-sandbox.jsonl")])
    assert main() == 0


def test_replay_treats_unicode_separator_as_json_content(tmp_path):
    root = tmp_path / "library\u2028location"
    settings = Settings.load({"LIBRARY_ROOT": str(root)}, cwd=tmp_path)
    assert asyncio.run(execute(settings, PROFILE, transport=transport())) == 0
    (trace,) = settings.trace_dir.glob("*.jsonl")
    assert verify(trace).ok
    assert evidence(trace)[0][0] == "run.stage"
