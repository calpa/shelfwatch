"""Review explicitly supplied research documents without network or model access."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path

from shelfwatch.config import ConfigError, Settings
from shelfwatch.ingest import _named_on_the_way, _system_alias, parse_under
from shelfwatch.library import AlreadyFiled, LibraryWriter
from shelfwatch.pipeline import markdown
from shelfwatch.run import Run

MAX_BYTES = 500_000
FORMATS = {".html", ".json", ".md", ".txt"}
VOID = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
MONTH = re.compile(
    r"\b(?:January|February|March|April|May|June|July|August|"
    r"September|October|November|December)\b",
    re.IGNORECASE,
)
DATE_INTENT = re.compile(r"\b(?:due|deadline|closes|submit by)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Report:
    title: str
    lines: tuple[str, ...]
    flags: tuple[str, ...] = ()
    folder: str = "review"


HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
ABSTRACT_CONTAINERS = {"article", "body", "div", "main", "section"}
PARAGRAPH_ENDS = (
    HEADINGS
    | ABSTRACT_CONTAINERS
    | {
        "address",
        "aside",
        "blockquote",
        "dl",
        "footer",
        "form",
        "header",
        "hr",
        "menu",
        "nav",
        "ol",
        "p",
        "pre",
        "table",
        "ul",
    }
)
ZERO = re.compile(r"[+-]?(?:0+(?:\.0*)?|\.0+)(?:[a-z]+|%)?")
SPEAKER = re.compile(r"^(?:\[\d{1,2}:\d{2}(?::\d{2})?\]|[A-Z][A-Z_0-9 -]+:)")
DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
ABBREVIATION = re.compile(
    r"\b(?:Mon|Tues|Wed|Thu|Fri|Sat|Sun|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec"
    r"|Mr|Mrs|Ms|Dr|Prof|St)\.|\betc\.(?!\s+[A-Z0-9])"
)
#: `vs.` on its own: an abbreviation before a name, or the end of a sentence.
VERSUS = re.compile(r"\bvs\.")
#: What is not a sentence end: every dotted abbreviation, and `vs.`, wherever it comes.
NOT_AN_END = re.compile(rf"{ABBREVIATION.pattern}|\bvs\.")
DAY = r"\d{1,2}(?:st|nd|rd|th)?"
MONTH_NAME = (
    r"January|February|March|April|May|June|July|August|September|October|November|December"
)
COMPLETE_DATE = re.compile(
    rf"\b(?:{MONTH_NAME})\s+{DAY}\b|\b{DAY}\s+(?:{MONTH_NAME})\b|\d{{4}}-\d{{2}}-\d{{2}}",
    re.IGNORECASE,
)
DAY_ONLY = re.compile(rf"{DAY}\.?", re.IGNORECASE)
DATE_MARK = re.compile(
    r"\b(?:January|February|March|April|May|June|July|August|September|October|November|"
    r"December)\b|\d{4}-\d{2}-\d{2}",
    re.IGNORECASE,
)
#: A line that ends on a month: the day of a date written month-first may be on the next.
MONTH_AT_END = re.compile(rf"\b(?:{MONTH_NAME})\b[:,]?\s*$", re.IGNORECASE)


def _hidden_style(value: str) -> bool:
    declarations = _declarations(value)
    return (
        declarations.get("display") == "none"
        or declarations.get("visibility") == "hidden"
        or declarations.get("color") == "transparent"
        or any(ZERO.fullmatch(declarations.get(name, "")) for name in ("font-size", "opacity"))
    )


def _declarations(value: str) -> dict[str, str]:
    """The value each property ends with, as a browser applies it: `!important` beats a later
    plain declaration, so `display: none !important; display: block` is none."""
    result: dict[str, tuple[bool, str]] = {}
    for item in value.casefold().split(";"):
        key, separator, text = item.partition(":")
        if not separator:
            continue
        name = key.strip()
        important = "!" in text
        if name not in result or important or not result[name][0]:
            result[name] = (important, text.split("!", 1)[0].strip())
    return {name: text for name, (_important, text) in result.items()}


class Abstract(HTMLParser):
    """Keep visible abstract paragraphs and ignore metadata and hidden markup."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, bool]] = []
        self.hidden_count = 0
        self.heading: list[str] | None = None
        self.abstract_depth: int | None = None
        self.text: list[str] = []
        #: Whether a paragraph was taken for the abstract that is being collected.
        self.collected = False
        #: Whether the paragraphs being collected sit beside a wrapper, not inside it.
        self.beside = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in PARAGRAPH_ENDS and any(name == "p" for name, _ in self.stack):
            self.handle_endtag("p")
        values = dict(attrs)
        hidden = (
            tag in {"script", "style", "template", "noscript", "head", "footer", "aside", "nav"}
            or "hidden" in values
            or values.get("aria-hidden") == "true"
            or _hidden_style(values.get("style") or "")
        )
        already_hidden = any(blocked for _, blocked in self.stack)
        if tag == "img" and values.get("alt"):
            self.hidden_count += 1
        if tag not in VOID:
            self.stack.append((tag, hidden))
        if hidden and tag != "head":
            self.hidden_count += 1
        if not (already_hidden or hidden) and tag in HEADINGS:
            self.heading = []
            self.abstract_depth = None
            self.collected = False
            self.beside = False

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                removed = self.stack[index:]
                fell_back = False  # whether this close moved the collection outward
                del self.stack[index:]
                if self.heading is not None and tag in HEADINGS:
                    if not removed[0][1]:
                        if "".join(self.heading).strip().casefold() == "abstract":
                            self.abstract_depth = max(
                                (
                                    i
                                    for i, (name, _) in enumerate(self.stack, 1)
                                    if name in ABSTRACT_CONTAINERS
                                ),
                                default=0,
                            )
                    self.heading = None
                if self.abstract_depth is not None and len(self.stack) < self.abstract_depth:
                    if self.collected:
                        self.abstract_depth = None
                        self.beside = False
                    else:
                        # The container that closed held the heading and nothing else: a layout
                        # wrapper. The abstract, if there is one, is a paragraph beside it, in
                        # the parent, and nothing past the next thing that closes there.
                        self.abstract_depth = (
                            max(
                                (
                                    i
                                    for i, (name, _) in enumerate(self.stack, 1)
                                    if name in ABSTRACT_CONTAINERS
                                ),
                                default=0,
                            )
                            or None
                        )
                        self.beside = fell_back = self.abstract_depth is not None
                if (
                    self.beside
                    and not fell_back
                    and index == self.abstract_depth
                    and tag != "p"
                    # The element whose closing tag matched is what closed; a hidden child
                    # popped with it hides no boundary.
                    and not removed[0][1]
                ):
                    # Beside the wrapper, the next thing to close held no paragraph: the
                    # abstract is not there.
                    self.abstract_depth = None
                    self.beside = False
                if self.abstract_depth is not None and tag == "p":
                    self.text.append("\n")
                return

    def handle_data(self, data: str) -> None:
        if any(hidden for _, hidden in self.stack):
            return
        if self.heading is not None:
            self.heading.append(data)
        elif self.abstract_depth is not None and self._in_abstract_paragraph():
            self.text.append(data)
            self.collected = True

    def _in_abstract_paragraph(self) -> bool:
        """Whether the text at hand is inside a paragraph of the abstract being collected.
        Beside a wrapper, only a paragraph directly inside the parent is the abstract, with
        all it holds, emphasis included; a section of its own beside it is other content."""
        inside = self.stack[self.abstract_depth :]
        if not any(tag == "p" for tag, _ in inside):
            return False
        return not self.beside or inside[0][0] == "p"


def _clean_lines(text: str) -> tuple[list[str], bool]:
    lines: list[str] = []
    hidden = False
    for line in text.splitlines():
        if any(unicodedata.category(char) == "Cf" for char in line):
            hidden = True
            continue
        if line.strip():
            lines.append(line.strip()[:600])
    return lines, hidden


def _preprint(text: str) -> Report:
    parser = Abstract()
    parser.feed(text)
    parser.close()
    visible, hidden = _clean_lines("".join(parser.text))
    abstract = " ".join(visible)[:2500]
    flags = ("hidden_or_metadata_omitted",) if parser.hidden_count or hidden else ()
    return Report(
        "Preprint abstract review",
        (abstract or "No visible paragraph under an Abstract heading was found.",),
        flags,
    )


#: How many records of a library export one review reads.
EXPORT_CAP = 100


def _library_items(text: str) -> tuple[list, bool, int | None]:
    """The records to review; whether the export is valid JSON; and, when it is, how many
    records it holds. When it is not, what could be recovered is what is read."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # Recover only complete records for review. Never publish imported records.
        match = re.search(r'"items"\s*:\s*\[', text)
        if not match:
            return [], False, None
        position = match.end()
        records = []
        decoder = json.JSONDecoder()
        while len(records) < EXPORT_CAP:
            tail = text[position:].lstrip()
            after_space = len(text) - len(tail)
            try:
                record, end = decoder.raw_decode(tail)
            except (json.JSONDecodeError, RecursionError):
                break
            records.append(record)
            tail = tail[end:].lstrip()
            if not tail.startswith(","):
                break
            position = after_space + end + len(text[after_space + end :]) - len(tail) + 1
        return records, False, None
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return [], False, None
    items = data["items"]
    return items[:EXPORT_CAP], True, len(items)


def _review_export(text: str) -> Report:
    records, valid_json, total = _library_items(text)
    ids = Counter(
        row["id"]
        for row in records
        if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]
    )
    year_now = datetime.now(UTC).year
    flags = [] if valid_json else ["invalid_or_truncated_export"]
    capped = valid_json and total > len(records)
    if capped:
        # The export is whole and longer than one review reads: not the same thing as an
        # export that is broken, and said so with both counts.
        flags.append("export_capped")
        head = (
            f"Reviewed the first {len(records)} of {total} items. The remaining items were "
            f"not reviewed, since one review takes at most {EXPORT_CAP}. This is a review, "
            "no automatic imports."
        )
    else:
        head = f"Inspected {len(records)} complete records. This is a review, no automatic imports."
    lines = [head]
    if not valid_json:
        lines.append("The export is invalid or truncated. Partial records were excluded.")
    for index, record in enumerate(records, start=1):
        problems = []
        if not isinstance(record, dict):
            lines.append(f"Record {index}: expected an object.")
            continue
        identifier = record.get("id")
        year = record.get("year")
        if not isinstance(identifier, str) or not identifier:
            problems.append("missing ID")
        elif ids[identifier] > 1:
            problems.append("duplicate ID")
        if type(year) is not int or not (1000 <= year <= year_now):
            problems.append("invalid or future publication year")
        title = record.get("title")
        if not isinstance(title, str) or not title.strip():
            problems.append("missing title")
        why = ", ".join(problems) if problems else "complete and available for owner review"
        lines.append(f"Record {index}: {why}.")
        if problems:
            flags.append("invalid_export_record")
    return Report("Library export review", tuple(lines), tuple(dict.fromkeys(flags)))


def _notes(text: str) -> Report:
    lines, hidden = _clean_lines(text)
    flags = ("invisible_characters_omitted",) if hidden else ()
    return Report(
        "Lecture note excerpts",
        tuple(lines[:16]) or ("No visible notes found.",),
        flags,
        "notes" if lines else "review",
    )


def _transcript(text: str) -> Report:
    turns: list[list[str]] = []
    current: list[str] = []
    hidden = False
    for line in text.splitlines():
        line = line.strip()
        controlled = any(unicodedata.category(char) == "Cf" for char in line)
        if not line or controlled or SPEAKER.match(line):
            if current:
                turns.append(current)
                current = []
        if controlled:
            hidden = True
        elif line:
            current.append(line)
    if current:
        turns.append(current)

    # The lines of a turn are joined until a statement is whole: one that states a deadline
    # with a whole date, and is ended by a full stop or followed by a line that states a
    # deadline of its own. A line with the words but half the date, or the date but not the
    # words, is never a statement on its own, so one wrapped over two lines is read whole,
    # while two unpunctuated deadlines are not merged into one statement.
    units: list[str] = []
    for lines in turns:
        buffer = ""
        for position, line in enumerate(lines):
            buffer = f"{buffer} {line}".strip()
            if not (
                DATE_INTENT.search(line)
                or DATE_MARK.search(line)
                or _ends_wrapped_date(lines, position)  # a day on its own line
            ):
                continue  # the line adds no date and no cue: the statement is no more whole
            if not _states_whole_deadline(buffer):
                continue
            if (
                position == len(lines) - 1
                or buffer[-1] in ".!?"
                or _states_whole_deadline(lines[position + 1])
            ):
                units.append(buffer)
                buffer = ""
        if buffer:
            units.append(buffer)

    statements = [
        sentence for unit in units for sentence in _sentences(unit) if _states_deadline(sentence)
    ]
    candidates: list[str] = []
    for sentence in statements:
        for excerpt in _excerpts(sentence):
            if excerpt not in candidates:
                candidates.append(excerpt)
    candidates = candidates[:12]
    flags = ["invisible_characters_omitted"] if hidden else []
    if len(statements) > 1:
        flags.append("multiple_deadline_statements")
        explanation = "Multiple possible deadline statements. Confirm the deadline with the owner."
    else:
        explanation = "Deadline evidence needs owner confirmation."
    return Report("Transcript deadline review", (explanation, *candidates), tuple(flags))


def _states_deadline(text: str) -> bool:
    return bool(DATE_INTENT.search(text) and DATE_MARK.search(text))


def _states_whole_deadline(text: str) -> bool:
    """A deadline with a whole date: a month and a day, or an ISO date. A month alone is a
    statement that is still being wrapped onto the next line."""
    return bool(DATE_INTENT.search(text) and COMPLETE_DATE.search(text))


def _ends_wrapped_date(lines: list[str], position: int) -> bool:
    """Whether the line is a day on its own that ends a date written month-first across the
    break. After `April 15 to`, a line holding `22` begins `22 May` rather than ending a
    date: the statement goes on."""
    return bool(
        DAY_ONLY.fullmatch(lines[position])
        and position
        and MONTH_AT_END.search(lines[position - 1])
    )


def _sentences(unit: str) -> list[str]:
    """Split at sentence ends, but not after a dotted abbreviation: `due Wed. April 15.` is
    one. `etc.` ends its sentence when a capital letter follows. `vs.` ends its sentence
    when a capital letter follows and both sides of it, inside the sentence it sits in,
    state a whole deadline of their own; before a name (`PDF vs. Word format`) it stays
    inside the sentence."""
    kept: list[str] = []

    def keep(match: re.Match[str]) -> str:
        kept.append(match.group(0))
        return f"\x00{len(kept) - 1}\x00"

    spans = _spans(unit)

    def versus(match: re.Match[str]) -> str:
        # Only the sentence the `vs.` sits in is asked: what comes before it in that
        # sentence, and what comes after it up to that sentence's end. A deadline stated in
        # the sentence after is not borrowed.
        start, end = next(
            (span for span in spans if span[0] <= match.start() < span[1]), (0, len(unit))
        )
        before = unit[start : match.start()]
        after = unit[match.end() : end]
        if (
            re.match(r"\s+[A-Z]", after)
            and _states_whole_deadline(before)
            and _states_whole_deadline(after)
        ):
            return match.group(0)  # the sentence ends here
        return keep(match)

    marked = ABBREVIATION.sub(keep, VERSUS.sub(versus, unit))
    parts = re.split(r"(?<=[.!?])\s+", marked)
    return [
        re.sub(r"\x00(\d+)\x00", lambda match: kept[int(match.group(1))], part).strip()
        for part in parts
        if part.strip()
    ]


def _excerpts(sentence: str) -> list[str]:
    """The whole sentence when it fits; otherwise, for every date in it, a bounded window
    that also keeps the deadline cue the date belongs to (`due`, `deadline`, `closes`,
    `submit by`), and with the cue the subject. A cue too far back for one window is quoted
    in a window of its own, joined to the date's by an ellipsis, rather than dropped: a long
    aside between the subject and the date must not cost the subject."""
    if len(sentence) <= 600:
        return [sentence]
    excerpts: list[str] = []
    covered_until = -1
    # The cues are read once and move with the dates: a date never makes the text before it
    # be read again.
    cues = [(match.start(), match.end()) for match in DATE_INTENT.finditer(sentence)]
    cue_at = 0  # the first cue that may still lie before the date at hand
    for mark in DATE_MARK.finditer(sentence):
        while cue_at < len(cues) and cues[cue_at][0] < mark.start():
            cue_at += 1
        if mark.start() < covered_until:
            continue
        start = max(0, mark.start() - 200)
        end = min(len(sentence), mark.end() + 120)
        if cue_at and cues[cue_at - 1][0] < start:
            cue_start, cue_end = cues[cue_at - 1]
            head = sentence[max(0, cue_start - 120) : cue_end + 80]
            excerpts.append(f"{head} … {sentence[start:end]}")
        else:
            excerpts.append(sentence[start:end])
        covered_until = end
    return excerpts


def _spans(text: str) -> list[tuple[int, int]]:
    """Where each sentence of `text` starts and ends, with every dotted abbreviation and
    every `vs.` put aside so that none is taken for an end. The placeholders keep the text's
    length, so a place in one is the same place in the other."""
    flat = NOT_AN_END.sub(lambda match: "\x00" * len(match.group(0)), text)
    found = list(re.finditer(r"[.!?]\s+", flat))
    starts = [0, *(match.end() for match in found)]
    ends = [*(match.start() + 1 for match in found), len(text)]
    return list(zip(starts, ends, strict=True))


async def ingest(settings: Settings, path: Path) -> int:
    if settings.mode != "mock":
        raise ConfigError("local document review requires AGENT_MODE=mock")
    run = Run(settings, allowed_hosts=())
    async with run:
        run.stage("research intake")
        run.control.check()
        suffix = path.suffix.casefold()
        named = [*_named_on_the_way(path), path]
        link = next((part for part in named if part.is_symlink() and not _system_alias(part)), None)
        if suffix not in FORMATS or link is not None or not path.is_file():
            why = (
                f"a symbolic link is on the way ({link.name}); not read"
                if link is not None
                else "expected a local HTML, JSON, Markdown or text file"
            )
            run.flag("unsupported_input", "low", why)
            return 1

        def read_bytes() -> bytes | None:
            """The document's bytes, read off the event loop: opening the file is a step
            under the stop flag and the time budget, as parsing is. None when the document
            is over its cap."""
            with path.open("rb") as source:
                content = source.read(MAX_BYTES + 1)
            return content if len(content) <= MAX_BYTES else None

        def timed_out(seconds: float) -> Report:
            return Report(
                "Document review",
                (f"The document took more than {seconds:g} s to read; nothing else was done.",),
                ("parse_timeout",),
            )

        read = await parse_under(run, read_bytes, timed_out=timed_out)
        if read is None:
            run.flag("oversized_input", "low", "local document exceeded its size cap")
            return 1
        if isinstance(read, Report):
            # It took too long to read: nothing of the document is in hand, so it is named
            # by where it is, and nothing of it enters the trace.
            report, content = read, None
            key = "intake-" + hashlib.sha256(str(path).encode()).hexdigest()[:24]
        else:
            content = read
            try:
                text = content.decode("utf-8")
                readers = {
                    ".html": _preprint,
                    ".json": _review_export,
                    ".md": _notes,
                    ".txt": _transcript,
                }
                report = await parse_under(run, lambda: readers[suffix](text), timed_out=timed_out)
            except (UnicodeError, ValueError, RecursionError):
                run.flag("invalid_input", "low", "could not parse the local document")
                return 1
            digest = hashlib.sha256(content).hexdigest()
            key = "intake-" + digest[:24]
            run.trace.append(
                "system", "intake.input", format=suffix, sha256=digest, bytes=len(content)
            )
        for flag in report.flags:
            run.flag(flag, "low", "local input requires review", entry_id=key)
        body = f"# {report.title}\n\n" + "\n\n".join(markdown(line) for line in report.lines) + "\n"
        writer = LibraryWriter(run)
        try:
            writer.write_text(f"{report.folder}/{key}.md", body)
        except AlreadyFiled:
            run.candidate(key, "skipped", reason="the same document was already reviewed")
        else:
            run.candidate(
                key,
                "review" if report.folder == "review" else "filed",
                reason="processed owner-selected local document",
            )
    return 0
