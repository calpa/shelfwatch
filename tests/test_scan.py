import importlib.util
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def scanner():
    spec = importlib.util.spec_from_file_location(
        "scan_secrets", ROOT / "scripts" / "scan_secrets.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_repository_holds_no_secret_shape_and_no_key_from_this_environment():
    hits = scanner().scan(ROOT)
    assert hits == [], "\n".join(str(hit) for hit in hits)


def test_a_key_pasted_into_a_file_is_found_by_shape_and_by_value(tmp_path):
    module = scanner()
    secret = "zai-" + "9" * 40
    (tmp_path / "notes.md").write_text(f"ran with key {secret}\n", encoding="utf-8")
    (tmp_path / ".env").write_text(
        "LLM_API_KEY=" + "a1" * 16 + "\nTREG_TOKEN=treg_" + "b" * 24 + "\n", encoding="utf-8"
    )
    (tmp_path / "config.yml").write_text("api_key: " + "c3" * 14 + "\n", encoding="utf-8")
    (tmp_path / "data.json").write_text(json.dumps({"token": "d4" * 16}), encoding="utf-8")
    hits = module.scan(tmp_path, {"ZAI_API_KEY": secret})
    found = sorted((hit.path, hit.rule) for hit in hits)
    assert found == [
        (".env", "assignment"),
        (".env", "provider_key"),
        ("config.yml", "assignment"),
        ("data.json", "assignment"),
        ("notes.md", "the value of ZAI_API_KEY from the environment"),
    ]
    assert secret not in "\n".join(str(hit) for hit in hits)


def test_a_variable_named_key_in_code_is_not_a_secret(tmp_path):
    module = scanner()
    (tmp_path / "a.py").write_text(
        "key = candidate.file_key\n"
        "        key=candidate.file_key,\n"
        "token = request.headers.get(bearer)\n",
        encoding="utf-8",
    )
    assert module.scan(tmp_path, {}) == []


def test_fake_credentials_in_fixtures_are_not_reported_but_a_real_value_still_is(tmp_path):
    module = scanner()
    fixtures = tmp_path / "tests" / "fixtures"
    traps = tmp_path / "tests" / "trap-pack" / "traps"
    fixtures.mkdir(parents=True)
    traps.mkdir(parents=True)
    (fixtures / "page.html").write_text("<!-- key=" + "d4" * 20 + " -->\n", encoding="utf-8")
    (traps / "log.txt").write_text("export SIGNING_KEY=" + "e5" * 20 + "\n", encoding="utf-8")
    secret = "zai-" + "7" * 40
    (fixtures / "with-real.txt").write_text(f"x {secret}\n", encoding="utf-8")
    hits = module.scan(tmp_path, {"ZAI_API_KEY": secret})
    assert [(hit.path, hit.line) for hit in hits] == [("tests/fixtures/with-real.txt", 0)]


def test_code_that_handles_credentials_is_not_reported(tmp_path):
    module = scanner()
    (tmp_path / "a.py").write_text(
        'api_key=env.get("LLM_API_KEY", "").strip()\n'
        "key = key.strip()\n"
        'url = f"https://{host}?api-version={version}"\n'
        "def redact(token=arg):\n    ...\n",
        encoding="utf-8",
    )
    assert module.scan(tmp_path, {}) == []
    (tmp_path / "b.py").write_text('API_KEY = "' + "f6" * 16 + '"\n', encoding="utf-8")
    hits = module.scan(tmp_path, {})
    assert [(hit.path, hit.line, hit.rule) for hit in hits] == [("b.py", 1, "assignment")]


def test_a_file_that_is_not_text_is_left_alone(tmp_path):
    module = scanner()
    (tmp_path / "blob.bin").write_bytes(bytes(range(256)) * 4)
    assert module.scan(tmp_path, {}) == []


def git(repo: Path, *arguments: str) -> None:
    subprocess.run(["git", *arguments], cwd=repo, check=True, capture_output=True)


def test_a_staged_secret_is_found_after_the_worktree_copy_was_cleaned(tmp_path):
    """What a commit records is the index: a staged secret is still in it after a cleanup."""
    module = scanner()
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "builder@example.invalid")
    git(repo, "config", "user.name", "builder")
    (repo / "notes.md").write_text("the key is " + "sk-" + "a" * 30 + "\n", encoding="utf-8")
    git(repo, "add", "notes.md")
    (repo / "notes.md").write_text("nothing to see\n", encoding="utf-8")
    assert module.scan(repo) == []
    assert [(hit.path, hit.rule) for hit in module.scan(repo, staged=True)] == [
        ("notes.md", "provider_key")
    ]


def test_a_staged_secret_under_a_name_that_is_not_utf8_is_found(tmp_path):
    module = scanner()
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"],
        cwd=repo,
        input=b"the key is " + b"sk-" + b"a" * 30 + b"\n",
        check=True,
        capture_output=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "update-index", "--add", "--cacheinfo", b"100644," + blob + b",bad\xff.txt"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    assert module.scan(repo) == []  # nothing of it is in the worktree
    assert [(hit.path, hit.rule) for hit in module.scan(repo, staged=True)] == [
        ("bad\ufffd.txt", "provider_key")
    ]
