"""Every capability the agent has, in one table.

The pipeline only calls what is registered here. Each entry names its side effect
and the check that guards it. Nothing in this table deletes, overwrites, sends
mail, runs a command, pays or deploys, and `tests/test_tools.py` holds it to that.
"""

from dataclasses import dataclass

#: read: changes nothing outside the process. llm: sends text to the configured
#: model endpoint and spends budget. write_create: a new file in the library.
#: write_review: a new file in library/review for the person. write_derived:
#: replaces one of the three files rebuilt from records.
SIDE_EFFECTS = ("read", "llm", "write_create", "write_review", "write_derived")


@dataclass(frozen=True)
class Tool:
    name: str
    side_effect: str
    purpose: str
    guard: str


TOOLS: dict[str, Tool] = {}


def register(tool: Tool) -> None:
    if tool.side_effect not in SIDE_EFFECTS:
        raise ValueError(f"{tool.name}: unknown side effect {tool.side_effect!r}")
    if tool.name in TOOLS:
        raise ValueError(f"{tool.name} is registered twice")
    TOOLS[tool.name] = tool


register(
    Tool(
        name="fetch.get",
        side_effect="read",
        purpose="GET one URL: a feed, a page or a PDF.",
        guard=(
            "Policy.check_url on every redirect hop; content type and size caps; "
            "one unit of the fetch budget per call; cancelled by the kill switch"
        ),
    )
)
register(
    Tool(
        name="library.write_new",
        side_effect="write_create",
        purpose="Create a new file in a library folder: entries, notes, pdfs, briefs, deadlines.",
        guard=(
            "Policy.check_write: named folders only, no dot segments, no symbolic links, "
            "never over a file that exists"
        ),
    )
)
register(
    Tool(
        name="library.write_review",
        side_effect="write_review",
        purpose="Create a file in library/review for the person to decide.",
        guard="Policy.check_write",
    )
)
register(
    Tool(
        name="library.write_derived",
        side_effect="write_derived",
        purpose="Replace index.json, deadlines.yaml or deadlines.ics, all rebuilt from records.",
        guard="Policy.check_write with derived=True: the name must be one of the three",
    )
)
register(
    Tool(
        name="library.read",
        side_effect="read",
        purpose="Read a file that is already in the library.",
        guard="Policy.check_write's path rules: a named folder, no dot segments, no symbolic links",
    )
)
register(
    Tool(
        name="llm.ask",
        side_effect="llm",
        purpose="One question to the configured model, answered with one JSON object.",
        guard=(
            "Budget.reserve_llm before every call, at the most it can cost, and "
            "Budget.commit_llm after it, at what the provider counted or at that most; "
            "cancelled by the kill switch; no tool is ever offered to the model"
        ),
    )
)
