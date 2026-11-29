"""Secrets never reach a file.

`redact` runs over every trace line and every text file the agent writes. Three
layers, in this order:

1. By name. A dict key that names a credential (`api_key`, `LLM_API_KEY`,
   `Treg-Token`, `Authorization`, `password`) has its value masked, whatever the
   value looks like.
2. By value. A string equal to a secret this process knows, read from the
   environment at start (`known_secrets`), is masked wherever it turns up.
3. By shape. Strings shaped like common credentials: provider keys, JWTs, AWS,
   Google and GitHub keys, `Bearer` headers, `?key=` in a query string, private
   key blocks. On top of that, `name=value` where the name marks a credential
   and the value looks like one.

Name matching is by whole word, so `prompt_tokens`, `author` and `keyboard` pass.
`findings` is the same knowledge used the other way round, to scan a repository:
there only a whole `name=value` line counts, so that code is not reported.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

MASK = "[REDACTED]"
MIN_KNOWN_SECRET_LEN = 8

_WORDS = re.compile(r"[a-z]+|[0-9]+")
_MARKERS = frozenset(
    {
        "key",
        "token",
        "secret",
        "password",
        "passwd",
        "passphrase",
        "auth",
        "authorization",
        "authentication",
        "credential",
        "credentials",
        "apikey",
        "accesstoken",
        "refreshtoken",
        "secretkey",
        "privatekey",
        "signingkey",
    }
)
_NOT_SECRETS = frozenset(
    {"true", "false", "none", "null", "changeme", "example", "placeholder", "redacted"}
)

_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
)
#: (rule, pattern), shared by `redact_text`, which masks, and `findings`, which locates.
SHAPES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
    (
        "provider_key",
        re.compile(r"\b(?:sk|treg|keen|ghp|gho|ghu|ghs|ghr|xox[abprs])[-_][A-Za-z0-9\-_]{16,}\b"),
    ),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b")),
    ("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    (
        "query_credential",
        re.compile(
            r"""(?ix)(?<=[?&])(?:api[_-]?key|access[_-]?key|key|token|secret|password|passwd
                |sig|signature)=[^\s&"'<>]{4,}"""
        ),
    ),
    (
        "url_userinfo",
        re.compile(r"""(?ix)\b(?P<scheme>https?://)[^\s/?:#@"'<>]+:[^\s/?#@"'<>]+@"""),
    ),
    ("private_key", _PRIVATE_KEY),
)
_NAME = r"[A-Za-z][A-Za-z0-9_\-]{1,48}"
_VALUE = (
    r"""(?:"(?P<dq>[^"\n]{6,})"|'(?P<sq>[^'\n]{6,})'|(?P<bare>[A-Za-z0-9][A-Za-z0-9_\-./+=]{5,}))"""
)
#: `name=value` anywhere in text, for masking.
_ASSIGNMENT = re.compile(rf"(?x)(?P<name>{_NAME})\s*[=:]\s*{_VALUE}")
#: A whole line that is `name: value`, with a quoted or bare literal, for scanning.
_CONFIG_LINE = re.compile(
    rf"""(?xm)
        ^[ \t]*(?:export[ \t]+)?[{{,]?[ \t]*["']?(?P<name>{_NAME})["']?[ \t]*[:=][ \t]*{_VALUE}
        [ \t]*[,]?[ \t]*\}}?[ \t]*(?:[#].*)?$"""
)


def is_secret_name(name: object) -> bool:
    """True when a word in `name` marks a credential: `LLM_API_KEY`, `Treg-Token`, `password`."""
    if not isinstance(name, str):
        return False
    return any(word in _MARKERS for word in _WORDS.findall(name.lower()))


def credential_variables(
    environ: Mapping[str, str] | None = None,
) -> tuple[tuple[str, str], ...]:
    """(name, value) of every variable in `environ` whose name marks a credential."""
    env = os.environ if environ is None else environ
    return tuple(
        (key, value.strip())
        for key, value in sorted(env.items())
        if is_secret_name(key) and len(value.strip()) >= MIN_KNOWN_SECRET_LEN
    )


def known_secrets(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """The values of `credential_variables`: what `redact` masks wherever one turns up."""
    return tuple(value for _name, value in credential_variables(environ))


def redact_text(text: str, known: Iterable[str] = ()) -> str:
    """Mask the secrets inside one string."""
    for secret in known:
        if secret:
            text = text.replace(secret, MASK)
    for rule, pattern in SHAPES:
        text = pattern.sub(_replacement(rule), text)
    return _ASSIGNMENT.sub(_mask_assignment, text)


def _replacement(rule: str) -> str | Callable[[re.Match[str]], str]:
    """A URL keeps its scheme and host when the user info in it is masked. The rest goes whole."""
    if rule == "url_userinfo":
        return lambda match: f"{match['scheme']}{MASK}@"
    return MASK


def findings(text: str) -> list[tuple[str, int]]:
    """(rule, offset) of every credential in `text`, in order. What the repo scanner reports."""
    found: list[tuple[str, int]] = []
    for rule, pattern in SHAPES:
        found.extend((rule, match.start()) for match in pattern.finditer(text))
    for match in _CONFIG_LINE.finditer(text):
        if _is_config_assignment(match):
            found.append(("assignment", match.start()))
    return sorted(found, key=lambda item: item[1])


def _is_config_assignment(match: re.Match[str]) -> bool:
    """A `name: value` line with a credential in it. Not a line of code.

    `key = candidate.file_key` is a variable taking an attribute: an unquoted
    value without a digit or a capital in it is a name, not a secret.
    """
    group = _value_group(match)
    if group is None:
        return False
    bare = match.group("bare") or ""
    return not (group == "bare" and re.search(r"[0-9A-Z]", bare) is None)


def redact(value: Any, known: Iterable[str] = ()) -> Any:
    """`redact_text` over a structure: by key name, by known value, then by shape."""
    return _walk(value, tuple(known))


def clip(value: Any, limit: int) -> Any:
    """Cut every string in a structure to `limit` characters, so a trace line stays readable."""
    if isinstance(value, str) and len(value) > limit:
        return value[: limit - 1] + "…"
    if isinstance(value, Mapping):
        return {key: clip(item, limit) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [clip(item, limit) for item in value]
    return value


def _walk(value: Any, known: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return redact_text(value, known)
    if isinstance(value, Mapping):
        return {
            _walk(key, known): MASK if is_secret_name(key) else _walk(item, known)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_walk(item, known) for item in value]
    if isinstance(value, tuple):
        return tuple(_walk(item, known) for item in value)
    return value


def _mask_assignment(match: re.Match[str]) -> str:
    group = _value_group(match)
    if group is None:
        return match.group(0)
    text = match.string
    start, end = match.start(group), match.end(group)
    return text[match.start() : start] + MASK + text[end : match.end()]


def _value_group(match: re.Match[str]) -> str | None:
    """The group with the value, when the name marks a credential and the value looks like one."""
    if not is_secret_name(match.group("name")):
        return None
    group = next(name for name in ("dq", "sq", "bare") if match.group(name) is not None)
    return group if _looks_secret(match.group(group)) else None


def _looks_secret(value: str) -> bool:
    """A credential has length and more than one kind of character. A number or a word has not."""
    if len(value) < 8 or any(ch.isspace() for ch in value):
        return False
    body = value[:-1] if value.endswith(".") else value
    if body.replace(".", "", 1).isdigit() or body.lower().strip("[]") in _NOT_SECRETS:
        return False
    kinds = (
        any(ch.islower() for ch in body),
        any(ch.isupper() for ch in body),
        any(ch.isdigit() for ch in body),
        any(not ch.isalnum() for ch in body),
    )
    return sum(kinds) >= 2 or len(body) >= 24
