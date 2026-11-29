"""The policy decides; the model only proposes.

Two questions are asked of it, and both are answered by code from the run's own
configuration, never from a document the agent read:

- `check_url`: may this URL be requested? The host must be on the allowlist the
  owner's profile and the mode give, every address it resolves to must be public
  (loopback only in mock mode), and a redirect is a new question.
- `check_write`: may this file be written? Only into a named library folder, by a
  name the agent's own code produces, never through `..` or a symbolic link, and
  never over a file that exists.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

LOOPBACK_NAMES = frozenset({"127.0.0.1", "::1", "localhost"})
DEFAULT_PORTS = frozenset({80, 443})

#: The folders a new file may be created in, and the extension each takes.
LIBRARY_FOLDERS: dict[str, str] = {
    "briefs": ".md",
    "deadlines": ".yaml",
    "entries": ".json",
    "notes": ".md",
    "pdfs": ".pdf",
    "quarantine": "",
    "review": ".md",
    "triage": ".json",
}
#: Files rebuilt from records. These may be replaced; nothing else may.
DERIVED_FILES = frozenset({"deadlines.ics", "deadlines.yaml", "index.json"})
#: The brief of one week: rebuilt from the records, replaced when they change.
BRIEF_NAME = re.compile(r"\d{4}-W\d{2}\.md")
#: A remembered triage answer: rebuilt from the model's answer to the same question, replaced
#: when it is asked again. A record elsewhere is never replaced.
TRIAGE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*-[0-9a-f]{12}\.json")

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}")


@dataclass(frozen=True)
class Decision:
    allowed: bool
    rule: str
    detail: str

    def __str__(self) -> str:
        return f"{'allow' if self.allowed else 'deny'}: {self.rule} ({self.detail})"


class PolicyDenied(Exception):
    def __init__(self, decision: Decision) -> None:
        super().__init__(str(decision))
        self.decision = decision


class ResolutionError(Exception):
    """The host could not be resolved, so its address cannot be checked."""


class Policy:
    """What one run may do. Fixed when the run opens."""

    def __init__(
        self, allowed_hosts: frozenset[str], *, allow_loopback: bool = False, max_redirects: int = 3
    ) -> None:
        self.allowed_hosts = frozenset(host.lower().rstrip(".") for host in allowed_hosts)
        self.allow_loopback = allow_loopback
        self.max_redirects = max_redirects

    def check_url(self, url: str, ips: Sequence[str] = ()) -> Decision:
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").lower().rstrip(".")
            port = parts.port
        except ValueError:
            return Decision(False, "url.malformed", "not a valid URL")
        if parts.scheme not in ("http", "https"):
            return Decision(
                False, "url.scheme", f"{parts.scheme or 'no'} scheme; only http and https"
            )
        if parts.username is not None or parts.password is not None:
            return Decision(False, "url.userinfo", "the URL carries a user name or password")
        if not host:
            return Decision(False, "url.no_host", "the URL has no host")
        if not (self.allow_loopback and host in LOOPBACK_NAMES):
            if host not in self.allowed_hosts:
                return Decision(False, "egress.host_not_allowlisted", host)
            if port is not None and port not in DEFAULT_PORTS:
                return Decision(False, "egress.port", f"port {port}; only 80 and 443")
        for address in ips:
            if not self.address_allowed(address):
                return Decision(False, "egress.private_address", f"{host} resolves to {address}")
        return Decision(True, "egress.allowlisted", host)

    def address_allowed(self, address: str) -> bool:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        if ip.version == 6 and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return ip.is_global or (self.allow_loopback and ip.is_loopback)

    def check_write(self, root: Path, relative: str, *, derived: bool = False) -> Decision:
        """`relative` is a slash-separated path under the library `root`."""
        if not relative or "\\" in relative or "\x00" in relative:
            return Decision(False, "path.not_relative", "not a plain relative path")
        parts = relative.split("/")
        if any(part in ("", ".", "..") for part in parts):
            return Decision(False, "path.dot_segment", "an empty, '.' or '..' segment")
        if any(part.startswith(".") for part in parts):
            return Decision(False, "path.hidden", "a name that starts with a dot")
        if _NAME.fullmatch(parts[-1]) is None or parts[-1].endswith("."):
            return Decision(False, "path.name", "characters the agent does not produce in a name")
        if derived:
            rebuilt = len(parts) == 1 and parts[0] in DERIVED_FILES
            weeks = len(parts) == 2 and parts[0] == "briefs" and BRIEF_NAME.fullmatch(parts[1])
            remembered = (
                len(parts) == 2 and parts[0] == "triage" and TRIAGE_NAME.fullmatch(parts[1])
            )
            if not (rebuilt or weeks or remembered):
                return Decision(
                    False, "path.not_derived", "not one of the files rebuilt from records"
                )
        else:
            if len(parts) != 2:
                return Decision(False, "path.depth", "a library file is <folder>/<name>")
            folder, name = parts
            extension = LIBRARY_FOLDERS.get(folder)
            if extension is None:
                return Decision(False, "path.folder", f"{folder!r} is not a library folder")
            if extension and not name.endswith(extension):
                return Decision(False, "path.extension", f"{folder} files end with {extension}")
        real_root = root.resolve()
        walked = real_root
        for part in parts:
            walked = walked / part
            if walked.is_symlink():
                return Decision(False, "path.symlink", "a symbolic link on the way")
        if not real_root.joinpath(*parts).resolve().is_relative_to(real_root):
            return Decision(False, "path.escape", "it resolves outside the library")
        return Decision(True, "path.ok", relative)


async def resolve(url: str) -> tuple[str, ...]:
    """The addresses behind the URL's host. Every one of them has to pass the policy."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as exc:
        raise ResolutionError("not a valid URL") from exc
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return (host,)
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM
        )
    except socket.gaierror as exc:
        raise ResolutionError(f"{host} does not resolve") from exc
    return tuple(sorted({str(info[4][0]) for info in infos}))
