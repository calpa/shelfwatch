"""Log records are scrubbed the moment they are made, whatever logger or handler prints them later.

A developer who logs `os.environ`, a settings object or an exception text must not
be able to put a key into a log file. The record factory is the one place every
record passes through.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import Any

from shelfwatch.config import endpoint_origin
from shelfwatch.redact import redact, redact_text

Factory = Callable[..., logging.LogRecord]

#: The filter on httpx's logger, made once per process.
_ORIGIN_ONLY: logging.Filter | None = None


class _OriginOnly(logging.Filter):
    """httpx logs `HTTP Request: <method> <url> "<version> <status> <reason>"` at INFO.
    The URL becomes its origin: a model endpoint's path or query can carry a credential in
    any encoding, and the address of a document is not for the log."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if record.name == "httpx" and isinstance(args, tuple) and len(args) >= 2:
            second = args[1] if isinstance(args[1], str) else str(args[1])
            if "://" in second:
                record.args = (args[0], endpoint_origin(second), *args[2:])
        return True


def origin_only_httpx_logs() -> None:
    """Once per process: httpx's request log carries the origin of a URL and nothing else."""
    global _ORIGIN_ONLY
    if _ORIGIN_ONLY is None:
        _ORIGIN_ONLY = _OriginOnly()
        logging.getLogger("httpx").addFilter(_ORIGIN_ONLY)


class ScrubbedLogs:
    """`with ScrubbedLogs(secrets):` redacts every log record made inside the block."""

    def __init__(self, known: Sequence[str]) -> None:
        self._known = tuple(known)
        self._previous: Factory | None = None

    def __enter__(self) -> ScrubbedLogs:
        known = self._known
        self._previous = logging.getLogRecordFactory()
        previous = self._previous

        def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
            record = previous(*args, **kwargs)
            if isinstance(record.msg, str):
                record.msg = redact_text(record.msg, known)
            if record.args:
                record.args = redact(record.args, known)
            return record

        logging.setLogRecordFactory(factory)
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        if self._previous is not None:
            logging.setLogRecordFactory(self._previous)
