"""Settings: every limit the agent runs under, loaded from the environment and `.env`.

Nothing here comes from a document the agent reads. Untrusted content cannot
reach this module, so it cannot widen a budget, add a host or switch the mode.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from shelfwatch.redact import known_secrets

MODES = ("mock", "live")
BACKENDS = ("openai", "opencode")
#: The free model OpenCode serves without a key, when `LLM_BACKEND=opencode` names no other.
FREE_MODEL = "opencode/deepseek-v4.1-flash-free"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
MASK = "[REDACTED]"
#: The only query parameter an endpoint URL may carry. A name nobody listed as
#: safe may carry a credential, so every other name is refused, not looked up.
SAFE_QUERY_PARAMETERS = frozenset({"api-version"})
#: What the one safe parameter may hold and still be shown: a version, never anything else.
VERSION = re.compile(r"\d{4}-\d{2}-\d{2}(?:-[a-z]+)?|v?\d+(?:\.\d+){0,3}")
CREDENTIAL_IN_URL = (
    "LLM_BASE_URL must not carry a user name or a password; the key goes in LLM_API_KEY"
)
QUERY_NOT_ALLOWED = (
    "LLM_BASE_URL may carry only the api-version query parameter and no fragment; "
    "the key goes in LLM_API_KEY"
)
DEFAULTS = {
    "AGENT_MODE": "mock",
    "LIBRARY_ROOT": "./library",
    "STATE_DIR": "./state",
    "TRACE_DIR": "./traces",
    "RECORD_SESSION": "0",
    "PROFILE": "./profile.toml",
    "RUN_BUDGET_USD": "0.50",
    "DAILY_BUDGET_USD": "2.00",
    "TOTAL_BUDGET_USD": "5.00",
    "REPORT_SPEND_AT_USD": "3.00",
    # One cycle over the example profile takes about 75 model calls live (one triage per
    # candidate, an excerpt per filed paper, the deadlines); 120 leaves room for a longer
    # feed, and the USD limits still bound what a run can spend.
    "RUN_MAX_LLM_CALLS": "120",
    "RUN_MAX_FETCHES": "80",
    "RUN_MAX_SECONDS": "900",
    "LLM_BACKEND": "",
    "OPENCODE_BIN": "opencode",
    "LLM_TIMEOUT_S": "120",
    # The free model costs nothing: 0 is its price, and it needs no line in `.env`.
    "LLM_PRICE_IN_USD_PER_MTOK": "0",
    "LLM_PRICE_OUT_USD_PER_MTOK": "0",
}


class ConfigError(Exception):
    """A setting is missing or unsafe. The agent refuses to start."""


def safe_url(url: str) -> str:
    """`url` as it may be printed: no user name or password, and in the query only a version."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
        parameters = parse_qsl(parts.query, keep_blank_values=True)
    except ValueError:
        return "[not a valid URL]"
    netloc = (f"[{host}]" if ":" in host else host) + (f":{port}" if port is not None else "")
    query = urlencode(
        [
            (
                name,
                value
                if name.lower() in SAFE_QUERY_PARAMETERS and VERSION.fullmatch(value)
                else MASK,
            )
            for name, value in parameters
        ]
    )
    return urlunsplit((parts.scheme, netloc, parts.path, query, ""))


def endpoint_origin(url: str) -> str:
    """Where an endpoint is: scheme, host and port, and nothing of its path or query."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return "[not a valid URL]"
    netloc = (f"[{host}]" if ":" in host else host) + (f":{port}" if port is not None else "")
    return f"{parts.scheme}://{netloc}"


def download_ref(url: str) -> str:
    """Where a download was aimed, as it may be printed: the origin, and a digest of the
    whole URL. Someone who knows the URL can tell which one it was; a path cannot carry a
    credential, encoded or not, into a trace. The download itself uses the URL as it is."""
    digest = hashlib.sha256(url.encode("utf-8", "surrogatepass")).hexdigest()[:12]
    return f"{endpoint_origin(url)}#{digest}"


@dataclass(frozen=True)
class Budgets:
    """Hard limits: `run_*` and `seconds` for one run, `daily_usd` for a day, `total_usd` for good.

    `report_at_usd` is the total spend at which the owner wants to hear about it;
    0 never reports.
    """

    run_usd: float
    daily_usd: float
    total_usd: float
    report_at_usd: float
    llm_calls: int
    fetches: int
    seconds: float


def _extra_body(env: Mapping[str, str]) -> dict[str, Any]:
    """`LLM_EXTRA_BODY`: a JSON object added to every request for what an endpoint needs
    beyond the standard fields. For GLM, `{"thinking": {"type": "disabled"}}` keeps a
    small answer from being spent on reasoning. A standard field always wins over it.
    """
    raw = env.get("LLM_EXTRA_BODY", "").strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise ConfigError("LLM_EXTRA_BODY must be a JSON object") from exc
    if not isinstance(value, dict):
        raise ConfigError("LLM_EXTRA_BODY must be a JSON object")
    return value


#: The names an OpenAI-compatible endpoint gives the cap on an answer's length. Every
#: endpoint Shelfwatch has been run against takes `max_tokens`; OpenAI's o-series refuses it
#: and asks for `max_completion_tokens`. The agent sets the cap under either name to the
#: number it charges for; the owner only says which name the endpoint takes.
OUTPUT_CAP_FIELDS = ("max_tokens", "max_completion_tokens")


def _output_cap_field(env: Mapping[str, str]) -> str:
    name = env.get("LLM_OUTPUT_CAP_FIELD", "").strip() or OUTPUT_CAP_FIELDS[0]
    if name not in OUTPUT_CAP_FIELDS:
        raise ConfigError(f"LLM_OUTPUT_CAP_FIELD must be one of {OUTPUT_CAP_FIELDS}")
    return name


@dataclass(frozen=True)
class LLMSettings:
    """How a live run reaches a model. `api_key` is never printed or traced.

    `backend` is `openai` for any OpenAI-compatible chat endpoint with your own
    key, or `opencode` for a free model through the `opencode run` subprocess,
    with no key and no endpoint.
    """

    model: str
    backend: str = "openai"
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    price_in_per_mtok: float = 0.0
    price_out_per_mtok: float = 0.0
    opencode_bin: str = "opencode"
    timeout_s: float = 120.0
    #: What the owner adds to every request. Never traced; a standard field wins over it.
    extra_body: dict[str, Any] = field(default_factory=dict, repr=False)
    #: The name the endpoint gives the cap on an answer's length, one of `OUTPUT_CAP_FIELDS`.
    output_cap_field: str = "max_tokens"

    @property
    def endpoint(self) -> str:
        """`/chat/completions` on the path; a query such as `?api-version=` is kept."""
        parts = urlsplit(self.base_url)
        path = parts.path.rstrip("/") + "/chat/completions"
        return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> LLMSettings:
        timeout_s = _number(env, "LLM_TIMEOUT_S", 0.0)
        backend = _get(env, "LLM_BACKEND").lower()
        model = _get(env, "LLM_MODEL")
        if not backend:
            backend = "opencode" if model.startswith("opencode/") else "openai"
        if backend not in BACKENDS:
            raise ConfigError(f"LLM_BACKEND must be one of {BACKENDS}")
        if backend == "opencode":
            if _get(env, "LLM_BASE_URL"):
                raise ConfigError(
                    "LLM_BACKEND=opencode reaches the free model through OpenCode; "
                    "leave LLM_BASE_URL empty"
                )
            price_in = _number(env, "LLM_PRICE_IN_USD_PER_MTOK", 0.0, allow_minimum=True)
            price_out = _number(env, "LLM_PRICE_OUT_USD_PER_MTOK", 0.0, allow_minimum=True)
            chosen = model or FREE_MODEL
            if chosen != FREE_MODEL and (price_in <= 0 or price_out <= 0):
                # The free model costs nothing, and is the only one OpenCode is used for
                # without a price: anything else on an OpenCode install that is signed in
                # would be asked without anything being metered.
                raise ConfigError(
                    "LLM_BACKEND=opencode with a model other than the free one needs "
                    "LLM_PRICE_IN_USD_PER_MTOK and LLM_PRICE_OUT_USD_PER_MTOK above 0: "
                    "spend is metered before every call, so an unknown price cannot run"
                )
            return cls(
                backend="opencode",
                model=chosen,
                price_in_per_mtok=price_in,
                price_out_per_mtok=price_out,
                opencode_bin=_get(env, "OPENCODE_BIN"),
                timeout_s=timeout_s,
            )
        base_url = _get(env, "LLM_BASE_URL")
        if not base_url or not model:
            raise ConfigError(
                "live mode needs LLM_BASE_URL and LLM_MODEL for your own endpoint "
                "(see .env.example), or LLM_BACKEND=opencode for the free model"
            )
        try:
            parts = urlsplit(base_url)
            host = (parts.hostname or "").lower()
            port = parts.port
            carries_credential = parts.username is not None or parts.password is not None
            carries_other = "#" in base_url or any(
                name.lower() not in SAFE_QUERY_PARAMETERS
                for name, _value in parse_qsl(parts.query, keep_blank_values=True)
            )
        except ValueError as exc:
            raise ConfigError("LLM_BASE_URL is not a valid http(s) URL") from exc
        if parts.scheme not in ("http", "https") or not host or port == 0:
            raise ConfigError("LLM_BASE_URL must be an http(s) URL")
        if carries_credential:
            raise ConfigError(CREDENTIAL_IN_URL)
        if carries_other:
            raise ConfigError(QUERY_NOT_ALLOWED)
        if parts.scheme == "http" and host not in LOOPBACK_HOSTS:
            raise ConfigError(
                "LLM_BASE_URL must use https, unless it is a local model server on loopback"
            )
        price_in = _number(env, "LLM_PRICE_IN_USD_PER_MTOK", 0.0)
        price_out = _number(env, "LLM_PRICE_OUT_USD_PER_MTOK", 0.0)
        if price_in <= 0 or price_out <= 0:
            raise ConfigError(
                "live mode needs LLM_PRICE_IN_USD_PER_MTOK and LLM_PRICE_OUT_USD_PER_MTOK above 0: "
                "spend is metered before every call, so an unknown price cannot run"
            )
        return cls(
            backend="openai",
            base_url=base_url,
            api_key=env.get("LLM_API_KEY", "").strip(),
            model=model,
            price_in_per_mtok=price_in,
            price_out_per_mtok=price_out,
            timeout_s=timeout_s,
            extra_body=_extra_body(env),
            output_cap_field=_output_cap_field(env),
        )


def _budgets(env: Mapping[str, str]) -> Budgets:
    """The hard limits, read and checked on their own."""
    budgets = Budgets(
        run_usd=_number(env, "RUN_BUDGET_USD", 0.0),
        daily_usd=_number(env, "DAILY_BUDGET_USD", 0.0),
        total_usd=_number(env, "TOTAL_BUDGET_USD", 0.0),
        report_at_usd=_number(env, "REPORT_SPEND_AT_USD", 0.0, allow_minimum=True),
        llm_calls=_integer(env, "RUN_MAX_LLM_CALLS", 1),
        fetches=_integer(env, "RUN_MAX_FETCHES", 1),
        seconds=_number(env, "RUN_MAX_SECONDS", 0.001),
    )
    if budgets.report_at_usd > budgets.total_usd:
        raise ConfigError("REPORT_SPEND_AT_USD cannot be above TOTAL_BUDGET_USD")
    return budgets


def ledger_settings(
    environ: Mapping[str, str] | None = None, cwd: Path | str | None = None
) -> tuple[Budgets, Path]:
    """The limits and the state folder, and nothing else: `shelf spend` must be able to
    read the ledger while the model or the library is misconfigured."""
    env, base = _environment(environ, cwd)
    return _budgets(env), _resolve(base, _get(env, "STATE_DIR"))


@dataclass(frozen=True)
class Settings:
    mode: str
    library_root: Path
    state_dir: Path
    trace_dir: Path
    profile_path: Path
    budgets: Budgets
    llm: LLMSettings | None
    #: The credential values the agent was started with. Kept for one reason: to
    #: scrub them from everything the agent writes. Never printed: no `repr`.
    secrets: tuple[str, ...] = field(default=(), repr=False, compare=False)
    #: `RECORD_SESSION=1`: keep what the run was shown and answered, that it may be replayed.
    record_session: bool = False

    @classmethod
    def load(
        cls, environ: Mapping[str, str] | None = None, cwd: Path | str | None = None
    ) -> Settings:
        """Build settings from `environ` (default: `os.environ`) over `.env` in `cwd`.

        A variable set in the real environment wins over the same one in `.env`.
        Every limit must be finite: the agent never runs without a cap.
        """
        env, cwd = _environment(environ, cwd)

        mode = _get(env, "AGENT_MODE").lower()
        if mode not in MODES:
            raise ConfigError(f"AGENT_MODE must be one of {MODES}")

        library_root = _resolve(cwd, _get(env, "LIBRARY_ROOT"))
        _check_library_root(library_root, cwd.resolve())

        budgets = _budgets(env)

        return cls(
            mode=mode,
            library_root=library_root,
            state_dir=_resolve(cwd, _get(env, "STATE_DIR")),
            trace_dir=_resolve(cwd, _get(env, "TRACE_DIR")),
            profile_path=_resolve(cwd, _get(env, "PROFILE")),
            budgets=budgets,
            llm=LLMSettings.from_env(env) if mode == "live" else None,
            secrets=known_secrets(env),
            record_session=_get(env, "RECORD_SESSION") == "1",
        )


def state_dir(environ: Mapping[str, str] | None = None, cwd: Path | str | None = None) -> Path:
    """The state folder and nothing else: `shelf stop` must work whatever else is misconfigured."""
    env, base = _environment(environ, cwd)
    return _resolve(base, _get(env, "STATE_DIR"))


def _environment(
    environ: Mapping[str, str] | None, cwd: Path | str | None
) -> tuple[dict[str, str], Path]:
    """The environment over `.env`: a variable set in the real environment wins over the file."""
    env = dict(os.environ if environ is None else environ)
    base = Path(cwd) if cwd else Path.cwd()
    env_file = base / ".env"
    if env_file.is_file():
        for key, value in _parse_env_file(env_file).items():
            env.setdefault(key, value)
    return env, base


def _get(env: Mapping[str, str], name: str) -> str:
    """The variable's value, or its default. An empty variable counts as unset."""
    return env.get(name, "").strip() or DEFAULTS.get(name, "")


def _resolve(cwd: Path, value: str) -> Path:
    path = Path(value).expanduser()
    return (path if path.is_absolute() else cwd / path).resolve()


def _check_library_root(root: Path, cwd: Path) -> None:
    """The library is its own folder: not `/`, home, the working folder, above it, or a file."""
    if (
        root == Path(root.anchor)
        or root in (Path.home(), cwd)
        or cwd.is_relative_to(root)
        or (root.exists() and not root.is_dir())
    ):
        raise ConfigError(
            "LIBRARY_ROOT must be a dedicated folder: not /, home, the working folder or "
            "above it, and not a file"
        )


def _number(
    env: Mapping[str, str], name: str, minimum: float, *, allow_minimum: bool = False
) -> float:
    raw = _get(env, name)
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number") from exc
    if not math.isfinite(value):
        raise ConfigError(f"{name} must be a finite number")
    if value < minimum or (value == minimum and not allow_minimum):
        relation = "at least" if allow_minimum else "greater than"
        raise ConfigError(f"{name} must be {relation} {minimum}")
    return value


def _integer(env: Mapping[str, str], name: str, minimum: int, maximum: int | None = None) -> int:
    raw = _get(env, name)
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a whole number") from exc
    if value < minimum or (maximum is not None and value > maximum):
        limit = f"at least {minimum}" if maximum is None else f"between {minimum} and {maximum}"
        raise ConfigError(f"{name} must be {limit}")
    return value


_INLINE_COMMENT = re.compile(r"\s+#")


def _parse_env_file(path: Path) -> dict[str, str]:
    """Read `KEY=VALUE` lines.

    A line starting with `#` is a comment. An unquoted value ends at ` #`; quote a
    value to keep a ` #` in it. Matching quotes around a value are removed.
    """
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            value = _INLINE_COMMENT.split(value, maxsplit=1)[0].rstrip()
        if key:
            values[key] = value
    return values
