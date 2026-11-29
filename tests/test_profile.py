from pathlib import Path

import pytest

from shelfwatch.profile import ProfileError, arxiv_url, load

ROOT = Path(__file__).resolve().parents[1]

MINIMAL = """
[topic]
name = "Prompt injection"
keywords = ["prompt injection"]

[owner]
user_agent_contact = "owner@example.org"

[[sources.deadlines]]
name = "Example 2027"
url = "https://example2027.github.io/"
"""


def write(tmp_path, text):
    path = tmp_path / "profile.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_the_example_profile_names_its_sources_and_the_hosts_they_allow():
    profile = load(ROOT / "profile.example.toml")
    assert [(source.kind, source.name) for source in profile.sources] == [
        ("feed", "NIST News"),
        ("deadline", "STALA 2027"),
        ("arxiv", "arXiv API"),
    ]
    assert profile.allow_hosts == frozenset(
        {"arxiv.org", "export.arxiv.org", "www.nist.gov", "stala-workshop.github.io"}
    )
    url = arxiv_url(profile)
    assert url.startswith("https://export.arxiv.org/api/query?")
    assert "max_results=10" in url and "abs%3A%22prompt+injection%22" in url
    assert profile.schedule == (("watch", "0 7 * * 1-5"), ("brief", "0 8 * * 1"))


def test_the_topic_keeps_its_name_when_the_profile_has_a_schedule():
    """Checking the schedule rebound the topic's name to its last key: with the example
    profile, the topic the model was told was called "brief"."""
    profile = load(ROOT / "profile.example.toml")
    assert profile.schedule == (("watch", "0 7 * * 1-5"), ("brief", "0 8 * * 1"))
    assert profile.topic_name == "Prompt injection and the security of LLM agents"
    assert profile.topic()["name"] == profile.topic_name


def test_an_arxiv_table_without_an_address_asks_the_api_on_its_own_host(tmp_path):
    path = write(tmp_path, MINIMAL + '\n[sources.arxiv]\ncategories = ["cs.CR"]\n')
    profile = load(path)
    arxiv = profile.arxiv
    assert (
        arxiv.name == "arxiv-export.arxiv.org" and arxiv.url == "https://export.arxiv.org/api/query"
    )
    assert "cat%3Acs.CR" in arxiv_url(profile) and profile.arxiv_max_results == 25


def test_a_profile_the_agent_cannot_trust_is_refused(tmp_path):
    cases = [
        (MINIMAL.replace("owner@example.org", "no-at-sign"), "user_agent_contact"),
        (MINIMAL.replace("https://", "http://"), "https URL"),
        (
            MINIMAL.replace("https://example2027", "https://" + "user:pw" + "@example2027"),
            "user information",
        ),
        (MINIMAL.replace('name = "Prompt injection"\n', ""), "needs a name"),
        (MINIMAL.replace('keywords = ["prompt injection"]', "keywords = []"), "keyword"),
        (MINIMAL.split("[[sources.deadlines]]")[0], "no sources"),
        (
            MINIMAL + "\n[sources.arxiv]\nmax_results = 5\n",
            "needs a query or categories",
        ),
        (MINIMAL + '\n[schedule]\nwatch = "every morning"\n', "five fields"),
        (MINIMAL.replace("https://example2027.github.io/", "https:///no-host"), "https URL"),
    ]
    for text, message in cases:
        with pytest.raises(ProfileError, match=message):
            load(write(tmp_path, text))


def test_no_more_than_three_feeds_are_read(tmp_path):
    feeds = "".join(
        f'\n[[sources.feeds]]\nname = "Feed {number}"\nurl = "https://feed{number}.example.org/rss"\n'
        for number in range(5)
    )
    profile = load(write(tmp_path, MINIMAL + feeds))
    assert [source.name for source in profile.feeds] == ["Feed 0", "Feed 1", "Feed 2"]
    assert load(write(tmp_path, MINIMAL + feeds)).arxiv is None


def test_a_missing_profile_says_where_to_start(tmp_path):
    with pytest.raises(ProfileError, match="profile.example.toml"):
        load(tmp_path / "nowhere.toml")


def test_a_profile_that_is_not_toml_is_refused(tmp_path):
    with pytest.raises(ProfileError, match="not valid TOML"):
        load(write(tmp_path, "[topic\nname ="))


def test_a_field_of_the_wrong_type_is_named_and_refused(tmp_path):
    """`max_results = "ten"` raised a ValueError out of the parser: the CLI printed a
    traceback instead of the configuration status, and the field was not named."""
    arxiv = MINIMAL + '\n[sources.arxiv]\nquery = "prompt injection"\nmax_results = 5\n'
    cases = [
        (arxiv.replace("max_results = 5", 'max_results = "ten"'), "max_results must be a whole"),
        (arxiv.replace("max_results = 5", "max_results = 2.5"), "max_results must be a whole"),
        (
            arxiv.replace('query = "prompt injection"', "query = 7"),
            "sources.arxiv.query must be text",
        ),
        (
            arxiv.replace("max_results = 5", 'categories = "cs.CR"'),
            "sources.arxiv.categories must be a list",
        ),
        (
            MINIMAL.replace('keywords = ["prompt injection"]', 'keywords = "prompt injection"'),
            "topic.keywords must be a list",
        ),
        (
            MINIMAL.replace("[[sources.deadlines]]", "[sources.deadlines]"),
            "sources.deadlines must be a list of tables",
        ),
        (MINIMAL + "\n[schedule]\nwatch = 5\n", "schedule.watch must be text"),
        ("schedule = 42\n" + MINIMAL, "schedule must be a table"),
    ]
    for text, message in cases:
        with pytest.raises(ProfileError, match=message):
            load(write(tmp_path, text))
