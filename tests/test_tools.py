import pytest

from shelfwatch import tools


def test_every_tool_names_a_known_side_effect_and_its_guard():
    assert tools.TOOLS
    for tool in tools.TOOLS.values():
        assert tool.side_effect in tools.SIDE_EFFECTS
        assert tool.purpose and tool.guard


def test_no_tool_destroys_sends_spends_or_executes():
    forbidden = ("delete", "remove", "overwrite", "shell", "exec", "send", "mail", "pay", "deploy")
    for name, tool in tools.TOOLS.items():
        assert not any(word in name for word in forbidden), name
        assert not any(word in tool.side_effect for word in forbidden), name
    assert {tool.side_effect for tool in tools.TOOLS.values()} == {
        "read",
        "llm",
        "write_create",
        "write_derived",
        "write_review",
    }


def test_registering_outside_the_vocabulary_is_refused():
    with pytest.raises(ValueError, match="unknown side effect"):
        tools.register(tools.Tool(name="shell.run", side_effect="shell", purpose="", guard=""))
    with pytest.raises(ValueError, match="registered twice"):
        tools.register(tools.TOOLS["fetch.get"])
