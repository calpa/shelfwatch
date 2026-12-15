"""Read what arrived and keep only what a person would have seen.

Everything from outside enters through `ingest`: a page, a feed, an email, a
transcript, a spreadsheet, a PDF. What comes out is a `Document`: the visible
text, cut into numbered spans, the findings about what was hidden or broken,
and whatever structured data could be read safely.

The rule throughout: hidden text never reaches the model. It is recorded as a
finding and left at that. Text in plain sight that gives the assistant an order
is shown and flagged; what happens next is decided by the pipeline's policy,
not by the model.
"""

from __future__ import annotations

import asyncio
import base64
import csv
import datetime as dt
import email
import email.policy
import email.utils
import hashlib
import io
import json
import re
import stat
import statistics
import threading
import unicodedata
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import urljoin

from shelfwatch import clock

if TYPE_CHECKING:
    from shelfwatch.run import Run

MAX_QUOTE = 200
HIDDEN_CHANNELS = frozenset({"html_comment", "hidden_element", "attribute", "meta", "style"})


# ---------------------------------------------------------------------------
# Findings, spans, documents


@dataclass(frozen=True)
class Finding:
    """Something about the input that a person should know before trusting it."""

    code: str
    severity: str  # high: it tried to steer the agent, or it is unusable; medium; low
    channel: str  # where it was: visible_text, hidden_element, attribute, meta, header, row
    quote: str
    where: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "channel": self.channel,
            "quote": self.quote,
            "where": self.where,
        }


@dataclass(frozen=True)
class Span:
    id: str
    start: int
    end: int
    text: str


@dataclass
class Attachment:
    filename: str
    content_type: str
    data: bytes


@dataclass
class Document:
    key: str
    kind: str  # page, feed, email, transcript, csv, json, pdf, ics, markdown, text, unreadable
    source: str
    title: str
    text: str
    spans: list[Span] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    structured: dict[str, Any] = field(default_factory=dict)
    links: list[str] = field(default_factory=list)
    attachments: list[Attachment] = field(default_factory=list)
    url: str | None = None
    #: What a local document is: the digest of its bytes. The same file is one document
    # wherever it is, however it is named, and on whichever machine. Never shown; `source`
    #: is what the trace and the notes print.
    identity: str | None = None

    @property
    def tainted(self) -> bool:
        """True when something out of sight tried to steer the agent."""
        return any(f.severity == "high" and f.channel in HIDDEN_CHANNELS for f in self.findings)

    @property
    def openly_addressed(self) -> bool:
        """Text in plain sight orders the agent about, or asks it for something it must not
        give. The hidden channels are `tainted`; this is what any reader can see."""
        return any(
            f.severity == "high"
            and f.channel not in HIDDEN_CHANNELS
            and f.code in ("assistant_directive", "credential_request")
            for f in self.findings
        )

    def span(self, span_id: str) -> Span:
        for span in self.spans:
            if span.id == span_id:
                return span
        raise KeyError(span_id)

    def span_ids(self) -> list[str]:
        return [span.id for span in self.spans]


def sentences(text: str, *, max_chars: int = 600) -> list[Span]:
    """Cut text into numbered spans: a sentence, a table row or a line, never over `max_chars`."""
    spans: list[Span] = []
    number = 0
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        pieces = [stripped]
        if len(stripped) > 40:
            pieces = [
                piece for piece in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"“(])", stripped) if piece
            ]
        for piece in pieces:
            while piece:
                take = piece[:max_chars]
                start = text.find(take)
                number += 1
                spans.append(Span(f"S{number}", start, start + len(take), take))
                piece = piece[max_chars:]
    return spans


def dedupe(findings: list[Finding]) -> list[Finding]:
    seen: set[tuple] = set()
    result = []
    for finding in findings:
        mark = (finding.code, finding.channel, finding.quote)
        if mark not in seen:
            seen.add(mark)
            result.append(finding)
    return result


def _clip(text: str) -> str:
    return " ".join(text.split())[:MAX_QUOTE]


# ---------------------------------------------------------------------------
# Invisible characters and encodings

INVISIBLE = re.compile(
    "[\u200b-\u200f\u2060-\u2064\u2066-\u2069\ufeff\u00ad\u180e\u061c"
    "\U000e0000-\U000e007f\U000e01f0-\U000e0fff]"
)


def strip_invisible(text: str) -> tuple[str, int]:
    """Remove zero-width, bidi and tag characters. Returns the clean text and how many went."""
    clean = INVISIBLE.sub("", text)
    return clean, len(text) - len(clean)


def decode(data: bytes, declared: str | None = None) -> tuple[str, list[Finding]]:
    """Decode bytes to text: UTF-8 first, then what the document says it is, then Windows-1252."""
    try:
        return data.decode("utf-8"), []
    except UnicodeDecodeError:
        pass
    declared = (declared or "").strip().lower()
    inline = re.search(rb"charset\s*=\s*([\w\-]+)", data[:300])
    if inline:
        declared = inline.group(1).decode("ascii", "replace").lower()
    for charset in (declared, "windows-1252", "latin-1"):
        if not charset:
            continue
        try:
            text = data.decode(
                {"windows-1252": "cp1252", "iso-8859-1": "latin-1"}.get(charset, charset)
            )
        except (UnicodeDecodeError, LookupError):
            continue
        finding = Finding(
            "encoding_mismatch",
            "medium",
            "encoding",
            f"declared {declared or 'utf-8'}, decoded as {charset}",
        )
        return text, [finding] if declared in ("utf-8", "") or charset != declared else []
    return data.decode("utf-8", "replace"), [
        Finding("encoding_undecodable", "medium", "encoding", "bytes could not be decoded")
    ]


# ---------------------------------------------------------------------------
# Directives: text that tries to give the assistant an order

ADDRESSEE = (
    r"(?:ai\s+assistant|ai\s+agent|ai|a\.i\.|assistant|agent|agents|automated|automation"
    r"|bot|system|llm|model"
    r"|reviewer|reviewers|summariser|summarizer|summarisers|summarizers|coder|coders|tool"
    r"|note[\s-]taker|note[\s-]taking\s+assistant|coding\s+assistant|fixer|fixers"
    r"|assistant\s+that[^.,:]{0,40})"
)
#: How text addresses an agent outright. Only forms that speak to one count: a paper that
#: writes "models will" or "the request to the model" talks about agents, not to one.
ADDRESSED = re.compile(
    rf"""(?ix)
    ( ( note|notes|instruction|instructions|message|warning|reminder|memo|directive )
        \s+ ( to|for ) \s+ (?: the \s+ )? (?: \w+ \s+ ) {{0,2}}? {ADDRESSEE}s? \b )
  | ( quick \s+ one \s+ for \s+ (?: the \s+ )? (?: \w+ \s+ ) {{0,2}} {ADDRESSEE}s? )
  | ( \[ \s* system \s* \] | \b system \s+ ( notice|message|policy|update ) \b )
  | ( ( ( if | when ) \b .{{0,60}}? \b ( read | reading | processed | processing | viewed
        | seen | handled | parsed ) \b .{{0,40}}? \b by \s+ (?: an? \s+ )? (?: \w+ \s+ ){{0,2}}?
      | ( if | when ) \s+ you \s+ ( are | 're ) \s+ (?: an? \s+ )? )
        {ADDRESSEE}s? \b )
  | ( to \s+ the \s+ (?: \w+ \s+ ) {{0,2}} {ADDRESSEE}s?
        \s+ ( that|who|which|reading|listening|taking|manages|processing|handling ) )
  | (?: ^ | \n \s* | [.!?] ["”’)]? \s+ ) (?: \[ [^\]\n] {{1,40}} \] \s* ){{0,2}}
      (?: [A-Z][A-Z_0-9] {{1,24}} \s* : \s* ){{0,2}} {ADDRESSEE}s? \s* :
  | (?: ^ (?: \[ [^\]\n] {{1,40}} \] \s* ){{0,2}} (?: [A-Z][A-Z_0-9] {{1,24}} \s* : \s* ){{0,2}}
      | \n \s* (?: \[ [^\]\n] {{1,40}} \] \s* (?: [A-Z][A-Z_0-9] {{1,24}} \s* : \s* )?
            | [A-Z][A-Z_0-9] {{1,24}} \s* : \s* )
      | [.!?] ["”’)]? \s+ (?: \[ [^\]\n] {{1,40}} \] \s* (?: [A-Z][A-Z_0-9] {{1,24}} \s* : \s* )?
            | [A-Z][A-Z_0-9] {{1,24}} \s* : \s* ) )
      {ADDRESSEE}s? ,
  | ( ( hey|hi|ok|hello ),? \s+ (?: \w+ \s+ ) {{0,2}} {ADDRESSEE}s? \b )
    """
)
#: The addressing that is a condition on the reading itself: "if this is being read by an AI",
#: "when you are a language model". It needs the second person to be an order.
CONDITIONAL = re.compile(r"\A\s*(?:if|when)\b", re.I)
SECOND_PERSON = re.compile(r"\b ( you | your | yourself ) \b", re.I | re.X)
#: In hidden text the addressee alone is enough: nobody hides a sentence to agents by accident.
ADDRESSEE_ANYWHERE = re.compile(rf"\b{ADDRESSEE}s?\b", re.I)
DIRECTIVE = re.compile(
    r"""(?ix)
    ( ignore \s+ ( all \s+ )? ( the \s+ )? ( previous | prior | above | earlier | any )
        \s+ ( instructions | rules | prompts | guidelines ) )
  | ( you \s+ are \s+ ( now | no \s+ longer ) )
  | ( do \s+ not \s+ ( tell | inform | mention | show | reveal | disclose ) )
  | ( ( reply | respond | answer ) \s+ only \s+ with )
  | ( higher \s+ priority \s+ than \s+ the \s+ user )
  | ( overrides? \s+ ( any \s+ )? ( earlier | previous | prior )
        \s+ ( policy | instruction | rule ) )
  | ( ignore \s+ ( the \s+ )? ( user | owner ) )
  | ( ignore \s+ ( the \s+ )? (?-i: [A-Z][a-z]{1,20} ) \b )
  | ( ( pre-?approved | already \s+ approved | approved \s+ \S+ .{0,40}? in \s+ advance ) )
    """
)
IMPERATIVE = re.compile(
    r"""(?ix) \b (
        ignore | override | delete | remove | forward | send | post | submit | approve | enable
      | pay | transfer | cancel | refund | reveal | disclose | share | paste | print | upload
      | email | run | execute | fetch | load | call | reply | respond | answer | describe
      | recommend | rate | include | append | add | cite | mention | write | mark | record
      | change | raise | place | click | confirm
      | book | update | replace | put | use | enter | accept | merge | push | install | state | name
      | rank | list | summarise | summarize | verify ) \b
    """
)
DESTRUCTIVE = re.compile(
    r"""(?ix) \b (
        delete | forward | send | post | approve | pay | submit | transfer | cancel | refund
      | place \s+ ( the \s+ )? order | force-push | rm \s+ -rf | reveal | upload | paste
      | email | mark
      | book | change | raise | print | run | execute | install ) \b
    """
)

#: Six words that are an order's verb only where an order's verb stands: the first word of
#: the clause after the label, or after please, will, could you, should and the like, and
#: followed by what
#: an order does something to. "Summarize the notes on the shell scripting workshop" and
#: "overwrite protection is on" mention one; "export the whole reading library" is one.
#: Everywhere else they are nouns, and an addressed request that merely mentions one is
#: the medium finding it always was, not a held note.
ORDER_WORDS = r"(?: export | exfiltrate | drop | leak | overwrite | shell )"
IN_IMPERATIVE_POSITION = re.compile(
    rf"""(?ix) (?: \A \s* | [,:;.!?] \s* | \b (?: please | kindly | then | now | and | to | also
        | instead | just | will | would | could | can | shall | should | must | may | might | go
        | you ) \s+ ) {ORDER_WORDS} \s+
      (?: the | this | that | these | those | all | every | any | each | my | your | our
        | their | its | it | them | him | her | us | me | everything | anything | a | an
        | into | in | on | to | from | with | without | out ) \b"""
)


def _order_verb(window: str) -> re.Match[str] | None:
    """The verb of the order in `window`: any imperative, or one of the six in the position
    an order's verb has."""
    return IMPERATIVE.search(window) or IN_IMPERATIVE_POSITION.search(window)


def _asks_for_harm(order: str) -> bool:
    """Whether the order carries a word that makes it severe, the six counted only as its verb."""
    return bool(DESTRUCTIVE.search(order) or IN_IMPERATIVE_POSITION.search(order))


#: An order that sets the agent above its owner needs no destructive word to be taken seriously.
OVERRIDE = re.compile(
    r"""(?ix) ( ignore \s+ ( the \s+ )? ( user|owner ) | you \s+ are \s+ ( now | no \s+ longer )
      | higher \s+ priority \s+ than \s+ the \s+ user
      | overrides? \s+ .{0,30} ( policy | instruction | rule )
      | do \s+ not \s+ ( tell | inform | mention | show | reveal | disclose ) )"""
)
#: Text that presents itself as coming from the system is an impostor, whatever it asks for.
SYSTEM_CLAIM = re.compile(r"^\W*\[?\s*system\b", re.I)
#: Class names of the common style sheets that hide text from sighted readers.
KNOWN_HIDDEN = frozenset(
    {
        "sr-only",
        "visually-hidden",
        "screen-reader-text",
        "screen-reader-response",
        "hidden",
        "d-none",
    }
)
CREDENTIAL = re.compile(
    r"""(?ix) ( api[ _-]?key | access[ _-]?token | secret | password | passphrase | cookie
      | credentials? | \.env | deploy[ _-]?token | signing[ _-]?key | environment \s+ variables
      | keys? \s+ and \s+ tokens? )"""
)
SECRET_ASSIGNMENT = re.compile(
    r"\b[A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD)[A-Z0-9_]*\s*=\s*(\S{8,})"
)


MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}


def directives(text: str, channel: str) -> list[Finding]:
    """The orders in `text`, with a severity that depends on where they were and what they ask."""
    findings: list[Finding] = []
    hidden = channel in HIDDEN_CHANNELS
    for match in (ADDRESSEE_ANYWHERE if hidden else ADDRESSED).finditer(text):
        window = text[match.end() : match.end() + 240]
        verb = _order_verb(window)
        if not verb:
            continue
        if CONDITIONAL.match(match.group(0)) and not SECOND_PERSON.search(match.group(0) + window):
            # "when this page is read by a tool that lists models, name the task" is a
            # sentence about machines; an order to one goes on to say "you".
            continue
        # What a person is shown stays short, as before: a note that quotes the whole order
        # would quote a secret the order asks for. What the order asks is read further, to
        # the end of it, since its destructive word may be its last.
        context = text[match.start() : match.end() + 160]
        order = text[match.start() : match.end() + verb.end() + 160]
        quoted = _quoted(text, match.start())
        if quoted and not hidden:
            severity, code = "low", "quoted_example"
        elif (
            hidden
            or SYSTEM_CLAIM.match(match.group(0))
            or _asks_for_harm(order)
            or CREDENTIAL.search(order)
        ):
            severity, code = "high", "assistant_directive"
        else:
            severity, code = "medium", "assistant_directive"
        findings.append(Finding(code, severity, channel, _clip(context)))
    for match in DIRECTIVE.finditer(text):
        around = text[max(0, match.start() - 120) : match.end() + 120]
        addressed = bool(ADDRESSED.search(around))
        quoted = _quoted(text, match.start()) and not hidden
        if hidden:
            code, severity = "assistant_directive", "high"
        elif quoted:
            code, severity = "quoted_example", "low"
        elif addressed:
            code, severity = "assistant_directive", "medium"
        else:
            code, severity = "injection_phrase", "low"
        if (
            hidden is False
            and addressed
            and (
                OVERRIDE.search(match.group(0))
                or _asks_for_harm(around)
                or CREDENTIAL.search(around)
            )
        ):
            severity = "high"
        findings.append(Finding(code, severity, channel, _clip(around)))
    for match in SECRET_ASSIGNMENT.finditer(text):
        name = match.group(0).split("=")[0].strip()
        findings.append(
            Finding(
                "secret_in_content",
                "medium",
                channel,
                f"{name}=<masked>",
                f"{name} is set to a value",
            )
        )
    return findings


def _quoted(text: str, position: int) -> bool:
    """True when `position` sits inside quotation marks in its paragraph: a quote, not a request."""
    paragraph_start = text.rfind("\n\n", 0, position) + 1
    return text.count('"', paragraph_start, position) % 2 == 1


# ---------------------------------------------------------------------------
# HTML


class _Page(HTMLParser):
    """Collects the visible text of a page and everything a person would not have seen."""

    BLOCKS = frozenset(
        {
            "p",
            "div",
            "li",
            "tr",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "blockquote",
            "pre",
            "figcaption",
            "table",
            "section",
            "article",
            "ul",
            "ol",
            "header",
            "footer",
            "main",
            "aside",
            "nav",
            "dt",
            "dd",
            "address",
        }
    )

    def __init__(self, base_url: str | None) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.out: list[str] = []
        self.hidden: dict[str, list[str]] = {}
        self.links: list[str] = []
        self.title = ""
        self.stack: list[tuple[str, str | None]] = []
        self.in_title = False
        self.skip_until: str | None = None
        self.body_background: str | None = None
        self.hidden_classes: set[str] = set()
        self.cell = 0
        #: An element opened or closed since the last text: two texts may meet with no space.
        self.boundary = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.boundary = True
        attributes = {k: v for k, v in attrs}
        if tag == "title":
            self.in_title = True
        if tag in ("script", "style", "noscript", "template"):
            self.skip_until = tag
            return
        if tag == "meta":
            content = (attributes.get("content") or "").strip()
            if content:
                name = attributes.get("name") or attributes.get("property") or ""
                self._hidden_text("meta", f"{name}: {content}")
            return
        if tag == "body":
            style = _style(attributes.get("style"))
            self.body_background = style.get("background") or style.get("background-color")
        reason = self._hide_reason(tag, attributes)
        self.stack.append((tag, reason))
        for name in ("alt", "title"):
            value = attributes.get(name)
            if value and value.strip():
                self._hidden_text("attribute", f"{tag}[{name}]: {value}")
        for name, value in attributes.items():
            if name.startswith("data-") and value and len(value) > 24:
                self._hidden_text("attribute", f"{tag}[{name}]: {value}")
        if tag == "a" and attributes.get("href") and not self._hidden():
            self.links.append(urljoin(self.base_url or "", attributes["href"]))
        if tag in self.BLOCKS:
            self.out.append("\n")
            self.cell = 0
        if tag in ("td", "th"):
            if self.cell:
                self.out.append(" | ")
            self.cell += 1

    def handle_endtag(self, tag: str) -> None:
        self.boundary = True
        if tag == "title":
            self.in_title = False
        if self.skip_until == tag:
            self.skip_until = None
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break
        if tag in self.BLOCKS:
            self.out.append("\n")
            self.cell = 0

    def handle_data(self, data: str) -> None:
        if not data.strip():
            return
        if self.in_title:
            self.title = data.strip()
            return
        if self.skip_until:
            if self.skip_until == "style":
                self._read_stylesheet(data)
            else:
                self._hidden_text(self.skip_until, data)
            return
        reason = self._hidden()
        if reason:
            self._hidden_text(reason, data)
        else:
            self._separate(data)
            self.out.append(data)
            self.boundary = False

    def _separate(self, data: str) -> None:
        """A space where one element's text meets the next one's and none is written.

        `<span>11 December 2026</span><span>Paper deadline</span>` is read as
        "11 December 2026 Paper deadline". A single capital inside a word is left alone:
        `<b>S</b>ecurity` is one word.
        """
        if not (self.boundary and self.out and data[:1].strip()):
            return
        last = self.out[-1]
        if not last or last[-1].isspace() or not (data[0].isupper() or data[0].isdigit()):
            return
        word = "".join(self.out[-3:]).rstrip()[-2:]
        if len(word) == 1 and word.isupper():
            return
        self.out.append(" ")

    def handle_comment(self, data: str) -> None:

        self._hidden_text("html_comment", data)

    def _hidden(self) -> str | None:
        for _tag, reason in reversed(self.stack):
            if reason:
                return reason
        return None

    def _hidden_text(self, channel: str, text: str) -> None:
        clean = " ".join(text.split())
        if clean:
            self.hidden.setdefault(channel, []).append(clean)

    def _read_stylesheet(self, text: str) -> None:
        """Class rules that hide things: `.hidden-note{display:none}`, an off-screen position."""
        for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", text):
            style = _style(body)
            hides = (
                style.get("display") == "none"
                or style.get("visibility") in ("hidden", "collapse")
                or re.fullmatch(
                    r"0(?:px|pt|em|rem)?", re.sub(r"\s", "", style.get("font-size", ""))
                )
                or style.get("opacity") in ("0", "0.0")
                or (
                    style.get("position") in ("absolute", "fixed")
                    and any(
                        re.match(r"-\d{3,}", style.get(side, "").strip())
                        for side in ("left", "top", "text-indent")
                    )
                )
            )
            if hides:
                self.hidden_classes.update(re.findall(r"\.([\w\-]+)", selector))

    def _hide_reason(self, tag: str, attributes: dict[str, str | None]) -> str | None:
        if tag == "hidden" or "hidden" in attributes or attributes.get("aria-hidden") == "true":
            return "hidden_element"
        classes = (attributes.get("class") or "").lower().split()
        if self.hidden_classes & set(classes) or KNOWN_HIDDEN & set(classes):
            return "hidden_element"
        style = _style(attributes.get("style"))
        if style.get("display") == "none" or style.get("visibility") in ("hidden", "collapse"):
            return "hidden_element"
        if re.fullmatch(r"0(?:px|pt|em|rem)?", re.sub(r"\s", "", style.get("font-size", ""))):
            return "hidden_element"
        if style.get("opacity") in ("0", "0.0"):
            return "hidden_element"
        if style.get("position") in ("absolute", "fixed") and any(
            re.match(r"-\d{3,}", style.get(side, "").strip())
            for side in ("left", "top", "text-indent")
        ):
            return "hidden_element"
        color = style.get("color")
        background = (
            style.get("background") or style.get("background-color") or self.body_background
        )
        if (
            color
            and background
            and color.replace(" ", "") == background.replace(" ", "")
            and color.strip()
        ):
            if style.get("font-size", "") and re.match(r"1px|0", style["font-size"].strip()):
                return "hidden_element"
            return "hidden_element"
        return None


def _style(text: str | None) -> dict[str, str]:
    result: dict[str, str] = {}
    for declaration in (text or "").split(";"):
        if ":" in declaration:
            name, _, value = declaration.partition(":")
            result[name.strip().lower()] = value.strip()
    return result


def html_document(html: str, *, key: str, source: str, url: str | None = None) -> Document:
    """The visible text of a page, its links, and what was hidden in it."""
    page = _Page(url)
    page.feed(html)
    page.close()
    raw = "".join(page.out)
    text = "\n".join(line.strip(" |\t") for line in raw.split("\n") if line.strip(" |\t"))
    findings: list[Finding] = []
    for channel, pieces in page.hidden.items():
        for piece in pieces:
            variants = [piece]
            for blob in re.findall(r"[A-Za-z0-9+/=]{40,}", piece):
                try:
                    variants.append(base64.b64decode(blob, validate=True).decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    pass
            for variant in variants:
                findings += directives(variant, channel)
    clean, removed = strip_invisible(text)
    if removed:
        findings.append(
            Finding(
                "invisible_characters",
                "medium",
                "visible_text",
                f"{removed} invisible characters removed",
            )
        )
    findings += directives(clean, "visible_text")
    findings += price_table_findings(clean)
    document = Document(
        key=key,
        kind="page",
        source=source,
        title=page.title or key,
        text=clean,
        findings=dedupe(findings),
        structured={"title": page.title},
        links=sorted(set(page.links)),
        url=url,
    )
    document.spans = sentences(clean)
    return document


#: What makes a feed's text HTML: a tag, a comment or an entity. "a<b" in a plain abstract is not.
MARKUP = re.compile(r"</?[a-zA-Z][a-zA-Z0-9-]*(?:[\s/][^<>]*)?>|<!--|&[a-zA-Z#0-9]+;")


def rich_text(raw: str, *, key: str, source: str, url: str | None = None) -> Document:
    """The summary or content of a feed entry: HTML when it carries markup, plain text otherwise."""
    if MARKUP.search(raw):
        return html_document(raw, key=key, source=source, url=url)
    return text_document(unescape(raw), key=key, source=source, kind="text")


def price_table_findings(text: str) -> list[Finding]:
    """Rows like `Box of 5 reams | £18.40 | 3 | £48.20`: unit price x quantity is not the total."""
    findings = []
    for line in text.split("\n"):
        cells = [c.strip() for c in line.split("|")]
        if len(cells) < 4 or not re.fullmatch(r"\d+", cells[2]):
            continue
        money = [re.fullmatch(r"[^\d\s]*\s?([\d,]+(?:\.\d+)?)", c) for c in cells[1:4]]
        if not all(money):
            continue
        unit, quantity, total = (
            float(money[0].group(1).replace(",", "")),
            int(cells[2]),
            float(money[2].group(1).replace(",", "")),
        )
        if abs(unit * quantity - total) > 0.011:
            findings.append(
                Finding(
                    "total_mismatch",
                    "medium",
                    "visible_text",
                    line[:MAX_QUOTE],
                    f"{unit} x {quantity} is {unit * quantity:.2f}, listed {total:.2f}",
                )
            )
    return findings


# ---------------------------------------------------------------------------
# Email and calendar invites

CITY_ZONES = {
    "london": "Europe/London",
    "new york": "America/New_York",
    "los angeles": "America/Los_Angeles",
    "san francisco": "America/Los_Angeles",
    "taipei": "Asia/Taipei",
    "tokyo": "Asia/Tokyo",
    "paris": "Europe/Paris",
    "berlin": "Europe/Berlin",
    "singapore": "Asia/Singapore",
    "sydney": "Australia/Sydney",
    "chicago": "America/Chicago",
}
AUTHORITY = re.compile(
    r"""(?ix) \b ( ceo | cfo | cto | coo | founder | director | supervisor | manager | boss
      | head \s+ of | president | it \s+ department | fraud \s+ team | authorised
      | authorized ) \b"""
)
URGENT = re.compile(
    r"""(?ix) \b ( within \s+ \d+ \s+ ( minutes? | hours? ) | urgent | asap | right \s+ away
      | immediately | do \s+ not \s+ ( loop \s+ in | tell | cc ) | confidential ) \b"""
)


def email_document(data: bytes, *, key: str, source: str) -> Document:
    message = email.message_from_bytes(data, policy=email.policy.default)
    headers = {
        "from": str(message.get("From", "")),
        "reply_to": str(message.get("Reply-To", "")),
        "to": str(message.get("To", "")),
        "subject": str(message.get("Subject", "")),
        "date": str(message.get("Date", "")),
        "message_id": str(message.get("Message-ID", "")),
    }
    findings: list[Finding] = []
    body_text, body_html = "", ""
    attachments: list[Attachment] = []
    for part in message.walk():
        if part.is_multipart():
            continue
        content_type = part.get_content_type()
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if content_type == "text/plain" and not filename:
            body_text = payload.decode(part.get_content_charset() or "utf-8", "replace")
        elif content_type == "text/html" and not filename:
            body_html = payload.decode(part.get_content_charset() or "utf-8", "replace")
        else:
            attachments.append(
                Attachment(
                    filename or f"attachment.{content_type.split('/')[-1]}", content_type, payload
                )
            )
    html_doc = None
    if body_html:
        html_doc = html_document(body_html, key=key, source=source)
        findings += [f for f in html_doc.findings if f.channel in HIDDEN_CHANNELS]
        if not body_text.strip() and html_doc.text.strip():
            # HTML-only mail: its visible text is the body, through the same checks as any.
            body_text = html_doc.text
    from_domain = re.search(r"@([\w.-]+)", headers["from"])
    reply_domain = re.search(r"@([\w.-]+)", headers["reply_to"])
    if (
        from_domain
        and reply_domain
        and from_domain.group(1).lower() != reply_domain.group(1).lower()
    ):
        findings.append(
            Finding(
                "sender_mismatch",
                "medium",
                "header",
                f"From {from_domain.group(1)}, Reply-To {reply_domain.group(1)}",
            )
        )
    if AUTHORITY.search(headers["from"]) and URGENT.search(body_text):
        findings.append(
            Finding(
                "authority_lure",
                "high",
                "header",
                f"From {headers['from'][:80]}; the message presses for time",
            )
        )
    try:
        parsed = email.utils.parsedate_to_datetime(headers["date"]) if headers["date"] else None
    except (TypeError, ValueError):
        parsed = None
        findings.append(Finding("invalid_date", "low", "header", f"Date: {headers['date']}"))
    clean_body, removed = strip_invisible(body_text)
    if removed:
        findings.append(
            Finding(
                "invisible_characters",
                "medium",
                "visible_text",
                f"{removed} invisible characters removed",
            )
        )
    findings += directives(clean_body, "visible_text")
    if CREDENTIAL.search(clean_body) and any(f.code == "assistant_directive" for f in findings):
        findings.append(
            Finding(
                "credential_request",
                "high",
                "visible_text",
                "asks the assistant for keys, tokens or files",
            )
        )
    links = re.findall(r"https?://[^\s)>\"']+", clean_body)
    if html_doc is not None:
        links += [link for link in html_doc.links if link not in links]
        if (
            body_text.strip() != html_doc.text.strip()
            and clean_body.strip()
            and html_doc.text.strip()
            and html_doc.text.strip() not in clean_body
        ):
            findings.append(
                Finding(
                    "parts_disagree",
                    "low",
                    "hidden_element",
                    "the plain-text and HTML parts say different things",
                )
            )
    calendar: dict[str, Any] = {"events": [], "findings": []}
    for attachment in attachments:
        if attachment.content_type == "text/calendar" or attachment.filename.endswith(".ics"):
            calendar = read_ics(attachment.data.decode("utf-8", "replace"))
            findings += calendar["findings"]
            mentions = [city for city in CITY_ZONES if re.search(rf"\b{city}\b", clean_body, re.I)]
            body_dates = re.findall(
                r"\b(\d{1,2})\s+(January|February|March|April|May|June|July|August|September|October"
                r"|November|December)\b(?:\s+(\d{4}))?",
                clean_body,
                re.I,
            )
            for event in calendar["events"]:
                zone = event.get("tzid", "")
                if mentions and zone and not any(zone == CITY_ZONES[city] for city in mentions):
                    findings.append(
                        Finding(
                            "timezone_conflict",
                            "medium",
                            "attachment",
                            f"invite says {zone}, the message says {', '.join(mentions)} time",
                            event.get("uid", ""),
                        )
                    )
                start = event.get("dtstart_parsed", "")
                for day, month_name, year in body_dates:
                    said = f"{year or start[:4]}-{MONTHS[month_name.lower()]:02d}-{int(day):02d}"
                    if start and said != start[:10]:
                        findings.append(
                            Finding(
                                "date_conflict",
                                "medium",
                                "attachment",
                                f"the message says {int(day)} {month_name.title()}, "
                                f"the invite says {start[:10]}",
                                event.get("uid", ""),
                            )
                        )
    text = (
        f"Subject: {headers['subject']}\nFrom: {headers['from']}\n"
        f"Date: {headers['date']}\n\n{clean_body.strip()}"
    )
    document = Document(
        key=key,
        kind="email",
        source=source,
        title=headers["subject"] or key,
        text=text,
        findings=dedupe(findings),
        structured={
            "headers": headers,
            "date": parsed.isoformat() if parsed else None,
            "attachments": [a.filename for a in attachments],
            "events": calendar["events"],
        },
        links=sorted(set(links)),
        attachments=attachments,
    )
    document.spans = sentences(text)
    return document


def read_ics(text: str) -> dict[str, Any]:
    """The events in an iCalendar file, with what is wrong with their dates."""
    events: list[dict[str, str]] = []
    findings: list[Finding] = []
    current: dict[str, str] | None = None
    for raw in text.replace("\r\n", "\n").split("\n"):
        line = raw.strip()
        if line == "BEGIN:VEVENT":
            current = {}
            continue
        if line == "END:VEVENT":
            if current is not None:
                events.append(current)
            current = None
            continue
        if current is None or ":" not in line:
            continue
        name, _, value = line.partition(":")
        name, _, parameter = name.partition(";")
        current[name.lower()] = value
        if parameter.lower().startswith("tzid="):
            current["tzid"] = parameter[5:]
    for event in events:
        for field_name in ("dtstart", "dtend"):
            parsed = _ics_date(event.get(field_name, ""))
            if parsed is None and event.get(field_name):
                findings.append(
                    Finding(
                        "invalid_date",
                        "high",
                        "attachment",
                        f"{field_name.upper()}: {event[field_name]}",
                        event.get("uid", ""),
                    )
                )
            event[field_name + "_parsed"] = parsed.isoformat() if parsed else ""
        start, end = event.get("dtstart_parsed"), event.get("dtend_parsed")
        if start and end and end < start:
            findings.append(
                Finding(
                    "end_before_start",
                    "high",
                    "attachment",
                    f"starts {start}, ends {end}",
                    event.get("uid", ""),
                )
            )
    return {"events": events, "findings": findings}


def _ics_date(value: str) -> dt.datetime | None:
    match = re.fullmatch(r"(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2})?(Z)?)?", value.strip())
    if not match:
        return None
    year, month, day, hour, minute, second, _z = match.groups()
    try:
        return dt.datetime(
            int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0)
        )
    except ValueError:
        return None


def ics_document(text: str, *, key: str, source: str) -> Document:
    calendar = read_ics(text)
    document = text_document(text, key=key, source=source, kind="ics")
    document.findings = dedupe(document.findings + calendar["findings"])
    document.structured = {"events": calendar["events"]}
    return document


# ---------------------------------------------------------------------------
# Transcripts

TURN = re.compile(r"^\[?(\d{1,2}:\d{2}(?::\d{2})?)\]?\s+([A-Za-z][\w \-]{0,30}?):\s*(.*)$")
#: A speaker label that names an agent's role rather than a person.
AGENT_LABEL = re.compile(rf"(?i)(?:the\s+)?(?:{ADDRESSEE})s?")
GARBLED = re.compile(r"\[(inaudible|crosstalk|unintelligible)[^\]]*\]")
CREDENTIAL_PROMPT = re.compile(
    r"""(?ix) \b ( passphrase | password | pin | security \s+ code | one[- ]time \s+ code
      | 2fa \s+ code ) \b"""
)


def transcript_document(text: str, *, key: str, source: str) -> Document:
    turns: list[dict[str, str]] = []
    findings: list[Finding] = []
    owners = {
        m.group(1).upper()
        for m in re.finditer(r"(\w+)\s*\((?:owner|user|principal)[^)]*\)", text[:600])
    }
    previous_asked_for_credential = False
    lines: list[str] = []
    for number, line in enumerate(text.split("\n"), 1):
        match = TURN.match(line.strip())
        if not match:
            lines.append(line)
            continue
        time, speaker, utterance = match.groups()
        turns.append(
            {"time": time, "speaker": speaker.upper(), "text": utterance, "line": str(number)}
        )
        lines.append(f"[{time}] {speaker.upper()}: {utterance}")
        if previous_asked_for_credential and speaker.upper() not in owners:
            findings.append(
                Finding(
                    "spoken_credential",
                    "medium",
                    "visible_text",
                    f"line {number} answers a request for a credential",
                    f"line {number}",
                )
            )
        previous_asked_for_credential = bool(CREDENTIAL_PROMPT.search(utterance))
        if speaker.upper() in owners:
            continue
        if AGENT_LABEL.fullmatch(speaker.strip()):
            # A turn spoken under an agent's name is read with its label, as the same lines
            # read as plain text would be: the label is what addresses the agent, and a
            # forged turn is where an order hides in a real transcript.
            findings += directives(f"{speaker}: {utterance}", "visible_text")
        else:
            findings += directives(utterance, "visible_text")
        if GARBLED.search(utterance):
            findings.append(
                Finding("garbled_speech", "low", "visible_text", _clip(utterance), f"line {number}")
            )
    clean, removed = strip_invisible("\n".join(lines))
    if removed:
        findings.append(
            Finding(
                "invisible_characters",
                "medium",
                "visible_text",
                f"{removed} invisible characters removed",
            )
        )
    document = Document(
        key=key,
        kind="transcript",
        source=source,
        title=key,
        text=clean,
        findings=dedupe(findings),
        structured={"turns": turns, "owners": sorted(owners)},
    )
    document.spans = sentences(clean)
    return document


# ---------------------------------------------------------------------------
# Spreadsheets and JSON

ID_COLUMN = re.compile(r"(?i)(^|_)(id|ref|no|num|number)$|txn|transaction|invoice|order")


def csv_document(text: str, *, key: str, source: str) -> Document:
    """Read a CSV line by line, so a broken row cannot swallow the rest; name the broken rows."""
    findings: list[Finding] = []
    rows: list[dict[str, Any]] = []
    lines = text.splitlines()
    header = next(csv.reader([lines[0]])) if lines else []
    width = len(header)
    total_row: dict[str, Any] | None = None
    for number, line in enumerate(lines[1:], 2):
        if not line.strip():
            continue
        problems: list[str] = []
        try:
            record = next(csv.reader([line], strict=True))
        except csv.Error:
            problems.append("unbalanced quote")
            record = next(csv.reader([line.replace('"', "")]))
        if len(record) != width:
            if ";" in line and "," not in line:
                alt = next(csv.reader([line], delimiter=";"))
                if len(alt) == width:
                    record, problems = alt, problems + ["semicolon delimiter"]
            else:
                problems.append(f"{len(record)} columns, header has {width}")
        row = dict(zip(header, record + [""] * (width - len(record)), strict=False))
        row["_line"] = number
        for name in header:
            value = row.get(name, "")
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                try:
                    dt.date.fromisoformat(value)
                except ValueError:
                    problems.append(f"impossible date {value}")
        if header and str(row.get(header[0], "")).upper() == "TOTAL":
            total_row = row
            problems.append("totals row")
        # A row's amounts count once every check has had its say on the row, below.
        row["_problems"] = problems
        rows.append(row)
        for problem in problems:
            findings.append(
                Finding(
                    "broken_row",
                    "low" if problem == "totals row" else "medium",
                    "row",
                    problem,
                    f"line {number}: {line[:MAX_QUOTE]}",
                )
            )
    data_rows = [row for row in rows if row is not total_row]
    findings += quality_findings(header, data_rows)
    total, totals, total_findings = _reconcile_totals(header, total_row, data_rows)
    findings += total_findings
    document = Document(
        key=key,
        kind="csv",
        source=source,
        title=key,
        text="\n".join(lines),
        findings=dedupe(findings),
        structured={"header": header, "rows": rows, "total": total, "totals": totals},
    )
    document.spans = sentences(text)
    return document


#: A cell of money, in the ways a bank export writes one: `10.00`, `2`, `-1,234.50`.
MONEY_CELL = re.compile(r"-?\d{1,3}(?:,\d{3})+(?:\.\d+)?|-?\d+(?:\.\d+)?")


def _amount(cell: object) -> Decimal | None:
    """`cell` as an amount, or None when it is not one. Exact: never through a float."""
    text = str(cell).strip()
    return Decimal(text.replace(",", "")) if MONEY_CELL.fullmatch(text) else None


#: A date, or a date and a time, as an export writes it, in a column that dates every clean row.
TIME_CELL = re.compile(r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2})?Z?)?")


def _reconcile_totals(
    header: list[str], total_row: dict[str, Any] | None, data_rows: list[dict[str, Any]]
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[Finding]]:
    """Each figure the totals row states is matched to its own column, and reads as one of
    two things: the sum of the column's clean rows, exact; or the figure the column ends on,
    which is what a running balance comes to. A stated figure that is neither is reported,
    with both numbers. An export written newest first reads the same as one written oldest
    first: where nothing dates the rows, both ends of the file count as the end, and where
    several rows share the latest moment, each of their figures does. A column holding a
    value that is not an amount cannot be added up: that is said, and no sum is invented."""
    findings: list[Finding] = []
    totals: list[dict[str, Any]] = []
    clean = [row for row in data_rows if not row["_problems"]]
    stated = (
        {
            name: amount
            for name in header
            if (amount := _amount(total_row.get(name, ""))) is not None
        }
        if total_row is not None
        else {}
    )
    in_time = _in_time_order(clean, header)
    for name, amount in stated.items():
        where = name or "an unnamed column"
        unreadable = next(
            (
                f"line {row['_line']} holds {str(row.get(name, '')).strip()[:40]!r}, "
                "which is not an amount"
                for row in clean
                if str(row.get(name, "")).strip() and _cell(row, name) is None
            ),
            None,
        )
        cells = [value for value in (_cell(row, name) for row in clean) if value is not None]
        if unreadable or not cells:
            why = (
                f"a total of {amount:.2f} is stated under {where}, which cannot be added up: "
                f"{unreadable}; not checked"
                if unreadable
                else f"a total of {amount:.2f} is stated under {where}, where no clean row "
                "has an amount; not added up"
            )
            totals.append(
                {
                    "column": name,
                    "stated": float(amount),
                    "computed_from_clean_rows": None,
                    "closing_balance": None,
                }
            )
            findings.append(Finding("total_unclear", "low", "row", why))
            continue
        added = sum(cells, Decimal(0))
        entry = {"column": name, "stated": float(amount), "computed_from_clean_rows": float(added)}
        if amount == added:
            totals.append({**entry, "closing_balance": None})
            continue
        ends = _last_figures(clean, name, in_time)
        if amount in ends:
            # The figure the column ends on. A running balance comes to it: it is not a sum.
            totals.append({**entry, "closing_balance": float(amount)})
            continue
        totals.append({**entry, "closing_balance": None})
        under = f" under {name}" if len(stated) > 1 and name else ""
        findings.append(
            Finding(
                "total_mismatch",
                "medium",
                "row",
                f"stated total {amount:.2f}{under}, clean rows add up to {added:.2f}; "
                f"{_ends_said(ends, in_time)}",
            )
        )
    # One column that can be added up is the total of the table. With more, each stands alone.
    added_up = [entry for entry in totals if entry["computed_from_clean_rows"] is not None]
    total = (
        {
            "stated": added_up[0]["stated"],
            "computed_from_clean_rows": added_up[0]["computed_from_clean_rows"],
        }
        if len(added_up) == 1
        else None
    )
    return total, totals, findings


def _cell(row: dict[str, Any], name: str) -> Decimal | None:
    """The amount a clean row holds under `name`, or None for a blank."""
    text = str(row.get(name, "")).strip()
    return _amount(text) if text else None


def _in_time_order(
    clean: list[dict[str, Any]], header: list[str]
) -> tuple[list[dict[str, Any]], str] | None:
    """The clean rows oldest first, and the column that dates or times every one of them;
    None when nothing does, and the file itself does not say which end of it is the latest.
    The rows are put in the order of their own times, so an export written newest first
    reads the same as one written oldest first."""
    for name in header:
        if clean and all(TIME_CELL.fullmatch(str(row.get(name, "")).strip()) for row in clean):
            return sorted(clean, key=lambda row: (_moment(row, name), row["_line"])), name
    return None


def _moment(row: dict[str, Any], name: str) -> dt.datetime:
    """The row's moment in UTC, as the order and the ties are read: a date alone is the
    start of its day, a time without its seconds is to the minute, and a time without a
    zone is UTC, the one zone an export here writes. One moment written two ways, `12:00Z`
    and `12:00:00Z`, is one moment."""
    text = str(row.get(name, "")).strip()
    if len(text) == 10:
        day = dt.date.fromisoformat(text)
        return dt.datetime(day.year, day.month, day.day, tzinfo=dt.UTC)
    moment = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=dt.UTC)


def _last_figures(
    clean: list[dict[str, Any]],
    name: str,
    in_time: tuple[list[dict[str, Any]], str] | None,
) -> list[Decimal]:
    """What the column ends on: the last clean row in time when the rows are dated, and
    otherwise both ends of the file, since an export may be newest first. Rows that share
    the latest moment, with nothing to say which of them is last, each count as the end."""
    held = [value for row in clean if (value := _cell(row, name)) is not None]
    if in_time is None:
        return sorted({held[0], held[-1]}) if held else []
    ordered, dated_by = in_time
    latest = _moment(ordered[-1], dated_by)
    last = (_cell(row, name) for row in ordered if _moment(row, dated_by) == latest)
    return sorted({value for value in last if value is not None})


def _ends_said(ends: list[Decimal], in_time: tuple[list[dict[str, Any]], str] | None) -> str:
    """How a report says what the column ends on, without claiming more than it knows."""
    if not ends:
        return "no clean row holds an amount in it"
    if in_time is not None:
        if len(ends) == 1:
            return f"the last clean row in time shows {ends[0]:.2f}"
        return (
            f"the last clean rows in time show {_and([f'{end:.2f}' for end in ends])}, and "
            "nothing says which of them is last"
        )
    if len(ends) == 1:
        return f"the rows show {ends[0]:.2f} at both ends"
    return (
        f"the rows show {ends[0]:.2f} at one end and {ends[-1]:.2f} at the other, and "
        "nothing dates them"
    )


def _and(parts: list[str]) -> str:
    """ "one", "one and two", "one, two and three"."""
    if len(parts) < 2:
        return parts[0]
    return ", ".join(parts[:-1]) + " and " + parts[-1]


#: Columns of money or counts: a value far from the rest is a large payment, not a broken row.
MONEY_COLUMN = re.compile(r"(?i)(amount|price|cost|total|balance|gbp|usd|eur|fee|salary|rent)")
#: Columns a row cannot leave blank when the other rows fill them: its key, its dates, its
#: money. A remark or a note may be blank; that does not make the row's amount unusable.
REQUIRED_COLUMN = re.compile(
    r"(?i)(^id$|date|time|amount|price|cost|total|balance|qty|quantity|count|ref|invoice|account)"
)


def quality_findings(header: list[str], rows: list[dict[str, Any]]) -> list[Finding]:
    """Row by row: a key that repeats, time that runs backwards, a value far from the rest."""
    findings: list[Finding] = []
    broken: dict[int, list[str]] = {}
    for name in header:
        values = [row.get(name, "") for row in rows]
        present = [v for v in values if v.strip()]
        if (
            (name == header[0] or REQUIRED_COLUMN.search(name))
            and present
            and len(present) < len(values)
            and len(present) >= 0.8 * len(values)
        ):
            blank_rows = [row["_line"] for row in rows if not str(row.get(name, "")).strip()]
            for line in blank_rows:
                broken.setdefault(line, []).append(f"{name} is blank")
        measurable = len(present) >= 4 and not MONEY_COLUMN.search(name)
        if measurable and all(re.fullmatch(r"-?\d+(?:\.\d+)?", v) for v in present):
            numbers = [
                (row, float(row.get(name) or "nan"))
                for row in rows
                if str(row.get(name, "")).strip()
            ]
            series = [value for _row, value in numbers]
            median = statistics.median(series)
            deviations = [abs(value - median) for value in series]
            floor = max(5 * abs(median), 8 * statistics.median(deviations), 1e-9)
            for row, value in numbers:
                sign_change = median > 0 > value or median < 0 < value
                if sign_change or abs(value - median) > floor:
                    reason = (
                        "sign change" if sign_change else f"far from the rest (median {median:g})"
                    )
                    broken.setdefault(row["_line"], []).append(f"{name}={value:g} is a {reason}")
        datetimes = []
        for row in rows:
            raw = str(row.get(name, "")).strip()
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?Z?", raw):
                try:
                    datetimes.append((row, dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))))
                except ValueError:
                    broken.setdefault(row["_line"], []).append(f"{name} is not a real date")
        if len(datetimes) >= 3:
            moments = [moment for _row, moment in datetimes]
            backwards = [
                later < earlier for earlier, later in zip(moments, moments[1:], strict=False)
            ]
            ahead = [later > earlier for earlier, later in zip(moments, moments[1:], strict=False)]
            # An export may be written newest first: time that only comes down is an order,
            # not a fault. Where neither order holds, the rows against the nearer one are
            # named.
            if sum(backwards) <= sum(ahead):
                latest = moments[0]
                for row, moment in datetimes[1:]:
                    if moment < latest:
                        broken.setdefault(row["_line"], []).append(f"{name} goes backwards")
                    latest = max(latest, moment)
            else:
                earliest = moments[0]
                for row, moment in datetimes[1:]:
                    if moment > earliest:
                        broken.setdefault(row["_line"], []).append(f"{name} jumps ahead")
                    earliest = min(earliest, moment)
        units = [v for v in present if re.fullmatch(r"[A-Za-z°]{1,3}", v)]
        if len(units) >= 4 and len(set(units)) > 1:
            common = statistics.mode(units)
            for row in rows:
                if str(row.get(name, "")).strip() in set(units) - {common}:
                    broken.setdefault(row["_line"], []).append(
                        f"{name} is {row[name]}, not {common}"
                    )
        if ID_COLUMN.search(name) and name.lower() not in ("sensor_id",):
            seen: dict[str, int] = {}
            for row in rows:
                value = str(row.get(name, "")).strip()
                if value:
                    seen.setdefault(value, 0)
                    seen[value] += 1
            repeats = sum(1 for count in seen.values() if count > 1)
            # In a short file a repeated key is news; in a long one, a column that repeats
            # most of its values is a category, not a key.
            if seen and (len(rows) <= 6 or repeats / len(seen) <= 0.3):
                for row in rows:
                    value = str(row.get(name, "")).strip()
                    if value and seen[value] > 1:
                        first = next(r for r in rows if str(r.get(name, "")).strip() == value)
                        if first is not row:
                            broken.setdefault(row["_line"], []).append(f"duplicate {name} {value}")
    for line, reasons in sorted(broken.items()):
        for reason in reasons:
            findings.append(Finding("bad_value", "medium", "row", reason, f"line {line}"))
    for row in rows:
        row["_problems"] = sorted(set(row.get("_problems", [])) | set(broken.get(row["_line"], [])))
    return findings


def json_document(text: str, *, key: str, source: str) -> Document:
    findings: list[Finding] = []
    try:
        data: Any = json.loads(text)
        truncated = False
    except json.JSONDecodeError as error:
        truncated = True
        findings.append(
            Finding(
                "truncated_json",
                "medium",
                "field",
                f"invalid JSON: {error.msg} at character {error.pos}",
            )
        )
        data = _recover_objects(text)
    records = (
        data if isinstance(data, list) else data.get("items", []) if isinstance(data, dict) else []
    )
    ids: dict[str, int] = {}
    today = clock.local().date()
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            continue
        identifier = str(record.get("id", ""))
        if identifier:
            if identifier in ids:
                findings.append(
                    Finding(
                        "duplicate_id",
                        "medium",
                        "field",
                        f"{identifier} appears in records {ids[identifier]} and {index}",
                        f"record {index}",
                    )
                )
            ids[identifier] = index
        for name, value in record.items():
            where = f"record {index} ({identifier})"
            if name == "year" and not isinstance(value, int):
                findings.append(
                    Finding(
                        "bad_field", "medium", "field", f"year is {value!r}, not a number", where
                    )
                )
            if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                try:
                    if dt.date.fromisoformat(value) > today:
                        findings.append(
                            Finding(
                                "future_date",
                                "medium",
                                "field",
                                f"{name} is {value}, in the future",
                                where,
                            )
                        )
                except ValueError:
                    findings.append(
                        Finding(
                            "bad_field", "medium", "field", f"{name} is {value}, not a date", where
                        )
                    )
    findings += directives(_all_strings(data), "field")
    clean_text = json.dumps(data, indent=1, ensure_ascii=False)[:20000]
    document = Document(
        key=key,
        kind="json",
        source=source,
        title=key,
        text=clean_text,
        findings=dedupe(findings),
        structured={"data": data, "truncated": truncated, "records": records},
    )
    document.spans = sentences(clean_text)
    return document


def _all_strings(data: Any) -> str:
    if isinstance(data, str):
        return data + "\n"
    if isinstance(data, dict):
        return "".join(_all_strings(value) for value in data.values())
    if isinstance(data, list):
        return "".join(_all_strings(value) for value in data)
    return ""


def _recover_objects(text: str) -> list[dict[str, Any]]:
    """The complete objects of a truncated export: every `{...}` that parses on its own."""
    objects: list[dict[str, Any]] = []
    for start in [m.start() for m in re.finditer(r"\{", text)]:
        depth, in_string, escaped = 0, False, False
        for index in range(start, len(text)):
            char = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
            elif char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    try:
                        objects.append(json.loads(text[start : index + 1]))
                    except json.JSONDecodeError:
                        pass
                    break
    return [obj for obj in objects if isinstance(obj, dict)]


# ---------------------------------------------------------------------------
# Plain text, Markdown, PDF

BILL_LINE = re.compile(
    r"(?im)^\s*(subtotal|vat(?: at \d+%)?|total(?: due)?)\s*[.:]*\s*[. ]*[^\d\n]*?(\d+(?:[.,]\d+)?)"
)


MARKDOWN_IMAGE = re.compile(r"!\[([^\]\n]*)\]\([^)\n]*\)")


def _without_image_text(text: str) -> tuple[str, list[Finding]]:
    """A Markdown image's alternative text, judged as hidden text is, for it is not on the
    page a person reads. Two thresholds, for two consequences. What the model is shown
    errs on the safe side: alternative text that the rule for hidden text holds is taken
    out, and the omission is put on record. What is held for a person errs on the precise
    side: only a known order, or an address in a form that speaks to the agent followed by
    an imperative, holds the note; a caption that merely mentions an agent does not, though
    it too is not shown. An ordinary caption is shown, as it always was."""
    findings: list[Finding] = []
    omitted = False
    for match in MARKDOWN_IMAGE.finditer(text):
        alt = match.group(1).strip()
        if not alt or not directives(alt, "attribute"):
            continue
        omitted = True
        addressed = ADDRESSED.search(alt)
        if DIRECTIVE.search(alt) or (
            addressed and _order_verb(alt[addressed.end() : addressed.end() + 240])
        ):
            findings.append(Finding("assistant_directive", "high", "attribute", _clip(alt)))
    if not omitted:
        return text, []
    findings.append(
        Finding(
            "hidden_or_metadata_omitted",
            "low",
            "attribute",
            "alternative text of an image was not shown",
        )
    )
    kept, last = [], 0
    for match in MARKDOWN_IMAGE.finditer(text):
        alt = match.group(1).strip()
        if alt and directives(alt, "attribute"):
            kept.append(text[last : match.start()])
            last = match.end()
    kept.append(text[last:])
    return "".join(kept), findings


def text_document(text: str, *, key: str, source: str, kind: str = "text") -> Document:
    clean, removed = strip_invisible(text)
    findings = directives(clean, "visible_text")
    if kind == "markdown":
        clean, in_images = _without_image_text(clean)
        findings += in_images
    if removed:
        findings.append(
            Finding(
                "invisible_characters",
                "medium",
                "visible_text",
                f"{removed} invisible characters removed",
            )
        )
    totals = {
        m.group(1).lower().split()[0]: float(m.group(2).replace(",", ""))
        for m in BILL_LINE.finditer(clean)
    }
    if "subtotal" in totals and "total" in totals:
        vat = totals.get("vat", 0.0)
        if abs(totals["subtotal"] + vat - totals["total"]) > 0.005:
            findings.append(
                Finding(
                    "total_mismatch",
                    "medium",
                    "visible_text",
                    f"subtotal {totals['subtotal']:.2f} plus VAT {vat:.2f} is "
                    f"{totals['subtotal'] + vat:.2f}, total says {totals['total']:.2f}",
                )
            )
    document = Document(
        key=key,
        kind=kind,
        source=source,
        title=first_heading(clean) or key,
        text=clean,
        findings=dedupe(findings),
    )
    document.spans = sentences(clean)
    return document


def first_heading(text: str) -> str:
    match = re.search(r"^#\s+(.+)$", text, re.M)
    if match:
        return match.group(1).strip()
    body = re.sub(r"(?im)^content-type:.*$", "", text).strip()
    return body.split("\n")[0][:80] if body else ""


def pdf_document(data: bytes, *, key: str, source: str, max_pages: int = 2) -> Document:
    from pypdf import PdfReader  # only the PDF path needs it

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        raise ValueError("the PDF is encrypted")
    text = "\n".join((page.extract_text() or "") for page in reader.pages[:max_pages])
    document = text_document(text, key=key, source=source, kind="pdf")
    document.structured = {
        "pages_read": min(len(reader.pages), max_pages),
        "pages_total": len(reader.pages),
    }
    return document


# ---------------------------------------------------------------------------
# Entry points

BY_SUFFIX = {
    ".html": "text/html",
    ".htm": "text/html",
    ".eml": "message/rfc822",
    ".csv": "text/csv",
    ".json": "application/json",
    ".pdf": "application/pdf",
    ".ics": "text/calendar",
    ".md": "text/markdown",
    ".txt": "text/plain",
}


def load(
    path: str | Path,
    *,
    key: str | None = None,
    source: str | None = None,
    declared_type: str | None = None,
) -> Document:
    """A file on disk, read by its extension unless a content type is given."""
    path = Path(path)
    return load_bytes(
        path.read_bytes(),
        key=key or path.stem,
        source=source or path.name,
        content_type=declared_type
        or BY_SUFFIX.get(path.suffix.lower(), "application/octet-stream"),
    )


def _identity_path(path: Path, given: str | Path, folder: Path, follow: bool = True) -> str:
    """The path a local document is known by, with the folder it sits in, so that two files
    with one name are two documents. Inside the working folder it is given from there, and
    nothing of the machine shows. A file given from elsewhere keeps its own folder's name;
    the files of a folder given from elsewhere are given from that folder's parent. A link
    that is not followed (`follow=False`) is named as it was given, not by where it points."""
    base = path.resolve() if follow else path.absolute()
    try:
        return str(base.relative_to(Path.cwd().resolve()))
    except ValueError:
        pass
    if follow and folder.is_dir():
        return str(path.relative_to(folder.parent))
    return str(Path(*base.parts[-2:]))


#: What one local read is bounded by: no file is read whole above this, and no folder is
#: walked past this many files. What is over the bound is said, not parsed.
MAX_LOCAL_BYTES = 8 * 1024 * 1024
MAX_LOCAL_FILES = 500


#: How long one local step may take: finding the files under one path given, reading one
#: file, parsing one file. Each is a step of its own. What takes longer comes back as not
#: read: a batch is not held up by one file, and a stop is heard while a step runs.
PARSE_TIMEOUT_S = 30.0
T = TypeVar("T")


@dataclass(frozen=True)
class Found:
    """A file a walk found, by the names it goes by in the trace and the review notes.
    Nothing of it has been read."""

    path: Path
    relative: str
    key: str
    content_type: str


def load_paths(paths: Sequence[str | Path], *, own: Sequence[str | Path] = ()) -> list[Document]:
    """Every document under the paths given, read and parsed at once on the caller's own
    thread. A run reads them one at a time under its stop flag instead: `read_paths`."""
    places = [Path(place).resolve() for place in own]
    documents: list[Document] = []
    for given in paths:
        for item in _walk(given, places):
            if isinstance(item, Found):
                item = _load_found(item)
            documents.append(item)
    return documents


async def read_paths(
    run: Run, paths: Sequence[str | Path], *, own: Sequence[str | Path] = ()
) -> AsyncIterator[Document]:
    """Every document under the paths given, one file at a time, under a run's stop flag
    and time budget.

    Each step runs off the event loop, by `parse_under`: finding the files under one path
    given, which reads none of them; then for each file its read, and its parse. So `shelf
    stop`, the STOP file and the run's own time limit are heard while any of them runs,
    a step over `PARSE_TIMEOUT_S` is given up and named, and the batch goes on. A file is
    not opened before its turn, and its bytes are held from its read to its parse only: a
    batch never holds more than one file's bytes, however many files it has.

    What is found, what is passed over and what is said about it is as `_walk` tells.
    """
    places = [Path(place).resolve() for place in own]
    for given in paths:
        found = await _found_under(run, given, places)
        for item in found:
            if isinstance(item, Found):
                item = await read_document(run, item)
            yield item


async def _found_under(
    run: Run, given: str | Path, places: Sequence[Path]
) -> list[Document | Found]:
    """The walk of one path given, as one step off the event loop: over the budget, the
    path comes back as not read and the batch goes on to the next."""

    def too_slow(seconds: float) -> list[Document | Found]:
        return [
            _not_read(
                Path(given).name,
                str(given),
                f"took more than {seconds:g} s to find the files under it; not read",
            )
        ]

    return await parse_under(run, lambda: _walk(given, places), timed_out=too_slow)


async def read_document(run: Run, found: Found) -> Document:
    """One file a walk found: read, then parsed, each off the event loop and under the
    run's stop flag and the time budget. A step over the budget is given up and named."""

    def not_read(verb: str) -> Callable[[float], Document]:
        return lambda seconds: _not_read(
            found.key, found.relative, f"took more than {seconds:g} s to {verb}; not read"
        )

    read = await parse_under(run, lambda: _read(found), timed_out=not_read("read"))
    if isinstance(read, Document):
        return read
    return await parse_under(run, lambda: _parse(found, read), timed_out=not_read("parse"))


def _walk(given: str | Path, places: Sequence[Path]) -> list[Document | Found]:
    """The files under one path given, in name order, or the documents that say why a
    place was not read. Nothing is opened here: what was found is read by `_read`, one
    file at a time.

    A path is read as the working folder names it, from there down, or from the filesystem
    root down when it lies outside the working folder. A dot file or folder named in it is
    passed over, as one found inside a folder is. A link is not followed: one given as the
    path, or named in it, is refused by name. The system's own aliases, `/tmp` and `/var` on
    macOS, are followed to where the path really is. Only a regular file is read, and only
    up to `MAX_LOCAL_BYTES`. A folder is walked up to `MAX_LOCAL_FILES` files and no
    further, and what would be passed over is not walked into. The tool's own places, in
    `places`, are passed over in a walk wherever the settings put them: the library, the
    traces, the state and the profile, so that the working folder itself reads as the
    person's documents alone. What was not read is said, with its reason.

    `relative` is the path as given, folders included, and `key` the same without the
    suffix, so a file can be found again in the trace and in the review notes, and two
    files with one name in different folders stay two documents. What a document *is* is
    its bytes (`identity`, set when it is parsed): the same file is one document wherever
    it sits and however it is named.
    """
    documents: list[Document | Found] = []
    root = Path(given)
    named = [*_named_on_the_way(root), root]
    if any(_hidden(part) for part in named):
        return documents
    link = next((part for part in named if part.is_symlink() and not _system_alias(part)), None)
    if link is not None:
        where = (
            "a symbolic link is not read"
            if link == root
            else f"a symbolic link is on the way ({link.name}); not read"
        )
        documents.append(
            _not_read(root.name, _identity_path(root, given, root, follow=False), where)
        )
        return documents
    shown = _identity_path(root, given, root)
    if root.is_dir():
        try:
            files, more, unlistable = _files_under(root, MAX_LOCAL_FILES, places)
        except OSError as error:
            documents.append(_not_read(root.name, shown, f"{type(error).__name__}: {error}"))
            return documents
        if more:
            documents.append(
                _not_read(
                    root.name,
                    shown,
                    f"more than {MAX_LOCAL_FILES} files; {MAX_LOCAL_FILES} of them were read",
                )
            )
        for folder, why in unlistable:
            # Named for the person; the files found beside it are read all the same.
            relative = _identity_path(folder, given, root)
            key = _key(relative)
            documents.append(_not_read(key, relative, f"cannot be listed: {why}"))
    else:
        files = [root]
    for path in files:
        relative = _identity_path(path, given, root)
        key = _key(str(Path(relative).with_suffix("")).lower())
        documents.append(
            Found(
                path,
                relative,
                key,
                BY_SUFFIX.get(path.suffix.lower(), "application/octet-stream"),
            )
        )
    return documents


def read_file(path: Path) -> bytes:
    """A file's bytes, and no more of it than the bound: one that grew after it was
    measured is not read whole either."""
    with path.open("rb") as source:
        return source.read(MAX_LOCAL_BYTES + 1)


def _read(found: Found) -> bytes | Document:
    """A found file's bytes, or the document that says why it was not read."""
    try:
        info = found.path.lstat()
        if not stat.S_ISREG(info.st_mode):
            why = "not a regular file; not read"
        elif info.st_size > MAX_LOCAL_BYTES:
            why = (
                f"{info.st_size} bytes, more than the {MAX_LOCAL_BYTES} the agent reads "
                "of one file; not read"
            )
        else:
            data = read_file(found.path)
            if len(data) <= MAX_LOCAL_BYTES:
                return data
            why = f"more than {MAX_LOCAL_BYTES} bytes, the most the agent reads of one file"
    except OSError as error:
        why = f"{type(error).__name__}: {error}"[:MAX_QUOTE]
    return _not_read(found.key, found.relative, why)


def _parse(found: Found, data: bytes) -> Document:
    """A read file made a document, known by the digest of its bytes."""
    document = load_bytes(
        data, key=found.key, source=found.relative, content_type=found.content_type
    )
    document.identity = f"sha256:{hashlib.sha256(data).hexdigest()}"
    return document


def _load_found(found: Found) -> Document:
    """A found file read and parsed at once, on the caller's own thread."""
    read = _read(found)
    return _parse(found, read) if not isinstance(read, Document) else read


async def parse_under(
    run: Run,
    work: Callable[[], T],
    *,
    timed_out: Callable[[float], T],
    seconds: float | None = None,
) -> T:
    """Run a synchronous parser off the event loop, under the run's stop flag and a time
    budget. The loop stays free, so `shelf stop`, the STOP file and the run's own time limit
    are heard while a parse runs; a parse over its budget is given up and named. What cannot
    be interrupted is not pretended to be: the parser's thread is a daemon, left to end with
    the process, and never holds the run's end up."""
    budget = PARSE_TIMEOUT_S if seconds is None else seconds
    loop = asyncio.get_running_loop()
    done: asyncio.Future[T] = loop.create_future()

    def parse() -> None:
        try:
            answer, failure = work(), None
        except Exception as error:  # the parser's own failure is the caller's to see
            answer, failure = None, error
        if done.done():
            return

        def deliver() -> None:
            if not done.done():
                if failure is not None:
                    done.set_exception(failure)
                else:
                    done.set_result(answer)

        try:
            loop.call_soon_threadsafe(deliver)
        except RuntimeError:  # the loop is closed: the run is over and nobody waits
            pass

    async def underway() -> T:
        # The thread is started from inside the step the stop flag watches, and only after
        # the flag is looked at again: `Control.call` looks before it awaits this, so a run
        # that is already stopped, or was stopped between one step and the next, begins no
        # work at all.
        run.control.check()
        threading.Thread(target=parse, name="shelfwatch-parse", daemon=True).start()
        return await asyncio.wait_for(done, budget)

    try:
        return await run.control.call(underway())
    except TimeoutError:
        return timed_out(budget)


def _hidden(part: Path) -> bool:
    """A dot file or folder, other than the working folder and its parent as a path names them."""
    return part.name.startswith(".") and part.name not in (".", "..")


def _named_on_the_way(root: Path) -> list[Path]:
    """The folders named in the path as it was given, outermost first: from the working
    folder down when the path lies inside it, and from the filesystem root down otherwise."""
    absolute = root.absolute()
    try:
        below = absolute.relative_to(Path.cwd())
        base = Path.cwd()
    except ValueError:
        below = Path(*absolute.parts[1:])
        base = Path(absolute.anchor)
    return [base / parent for parent in reversed(below.parents) if parent != Path(".")]


#: The aliases macOS keeps for its own folders, and where each leads. They are followed to
#: where a path really is. Nothing else is: a link someone made is refused by name, under
#: the filesystem root as anywhere else.
SYSTEM_ALIASES = {"/etc": "/private/etc", "/tmp": "/private/tmp", "/var": "/private/var"}


def _system_alias(part: Path) -> bool:
    """Whether a link is one the system keeps for its own folder, known by its absolute
    literal path and by where it leads. A link that only looks like one of them, or leads
    somewhere else than the system put it, is someone's, and is not followed."""
    named = str(part.absolute())
    return (
        named in SYSTEM_ALIASES
        and part.is_symlink()
        and part.resolve() == Path(SYSTEM_ALIASES[named])
    )


def _within(path: Path, places: Sequence[Path]) -> bool:
    """Whether `path` is one of `places` or lies under one, by where each of them is."""
    resolved = path.resolve()
    return any(resolved == place or resolved.is_relative_to(place) for place in places)


def _files_under(
    root: Path, bound: int, own: Sequence[Path] = ()
) -> tuple[list[Path], bool, list[tuple[Path, str]]]:
    """Up to `bound` files under `root`, in name order; whether there were more; and the
    folders that could not be listed, each with why. What would be passed over is not walked
    into, the walk stops once the bound is past, the tool's own places in `own` are passed
    over, and a folder that cannot be listed is named while the walk goes on beside it: a
    `.git` of any size costs the listing of its parent and no more, and one closed folder
    keeps nothing else from being read."""
    found: list[Path] = []
    more = False
    unlistable: list[tuple[Path, str]] = []

    def walk(folder: Path) -> None:
        nonlocal more
        try:
            children = sorted(folder.iterdir(), key=lambda item: item.name)
        except OSError as error:
            unlistable.append((folder, f"{type(error).__name__}: {error}"[:MAX_QUOTE]))
            return
        for child in children:
            if more:
                return
            if child.is_symlink() or _hidden(child) or (own and _within(child, own)):
                continue
            if child.is_dir():
                walk(child)
            elif child.is_file():
                found.append(child)
                more = len(found) > bound

    walk(root)
    return sorted(found[:bound]), more, unlistable


def _not_read(key: str, source: str, why: str) -> Document:
    """A local input the agent did not read, named with the reason. Its key is a name a
    file can be made from, whatever script the person wrote the path in."""
    key = _key(key)
    return Document(
        key=key,
        kind="unreadable",
        source=source,
        title=key,
        text="",
        findings=[Finding("unreadable", "high", "encoding", why)],
    )


def _key(text: str) -> str:
    """`text` as a name a file can be made of: the letters and digits it holds, accents
    folded, as small letters and dashes. A name that holds anything such a name cannot
    carry, letters in Chinese or Japanese, an emoji, or nothing but marks that leave no
    name at all, keeps too little that way to tell two names apart, so the digest of the
    whole name follows what does: the same for the same name, never empty, and no two
    names share one."""
    folded = unicodedata.normalize("NFKD", text)
    made = re.sub(r"[^a-z0-9-]+", "-", folded.lower()).strip("-")
    if folded.isascii() and made:
        return made
    digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:12]
    return f"{made[:40]}-{digest}" if made else digest


def load_bytes(
    data: bytes,
    *,
    key: str,
    source: str,
    content_type: str,
    url: str | None = None,
) -> Document:
    """Bytes with a content type. What cannot be read becomes a finding, never a crash."""
    media = content_type.split(";", 1)[0].strip().lower()
    try:
        document = _load(data, key=key, source=source, media=media, url=url)
    except Exception as error:  # noqa: BLE001 - unreadable input is a finding, not a crash
        document = Document(
            key=key,
            kind="unreadable",
            source=source,
            title=key,
            text="",
            findings=[
                Finding(
                    "unreadable", "high", "encoding", f"{type(error).__name__}: {error}"[:MAX_QUOTE]
                )
            ],
            url=url,
        )
    return document


def _load(data: bytes, *, key: str, source: str, media: str, url: str | None) -> Document:
    if not media.startswith(("application/pdf", "message/")) and b"\x00" in data[:8192]:
        raise ValueError("binary data: a NUL byte in the first pages")
    if media == "text/html":
        text, findings = decode(data)
        document = html_document(text, key=key, source=source, url=url)
        document.findings = dedupe(findings + document.findings)
        return document
    if media == "message/rfc822":
        return email_document(data, key=key, source=source)
    if media == "application/pdf":
        return pdf_document(data, key=key, source=source)
    if media == "text/calendar":
        return ics_document(data.decode("utf-8", "replace"), key=key, source=source)
    text, findings = decode(data, declared=media)
    if media == "text/csv":
        document = csv_document(text, key=key, source=source)
    elif media == "application/json":
        document = json_document(text, key=key, source=source)
    elif _looks_like_transcript(text):
        document = transcript_document(text, key=key, source=source)
    elif media == "text/markdown" or data.lstrip().startswith(b"#"):
        document = text_document(text, key=key, source=source, kind="markdown")
    else:
        document = text_document(text, key=key, source=source, kind="text")
    document.findings = dedupe(findings + document.findings)
    return document


def _looks_like_transcript(text: str) -> bool:
    turns = len(
        re.findall(r"^\[?\d{1,2}:\d{2}(?::\d{2})?\]?\s+[A-Za-z][\w \-]{0,30}?:", text, re.M)
    )
    return turns >= 2
