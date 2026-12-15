"""The agent's only way out to the network: a GET that is allowlisted, capped and cancellable."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import os
import ssl
import uuid
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from shelfwatch import __version__, events
from shelfwatch.config import download_ref, safe_url
from shelfwatch.control import Stopped
from shelfwatch.policy import PolicyDenied, ResolutionError

if TYPE_CHECKING:
    from shelfwatch.run import Run

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


@dataclass(frozen=True)
class FetchSpec:
    types: frozenset[str]
    max_bytes: int


#: What each purpose accepts. A response outside its spec is refused, not parsed.
SPECS: dict[str, FetchSpec] = {
    "feed": FetchSpec(
        frozenset(
            {
                "application/atom+xml",
                "application/json",
                "application/rss+xml",
                "application/xml",
                "application/x-www+xml",
                "text/plain",
                "text/xml",
            }
        ),
        5_000_000,
    ),
    "page": FetchSpec(frozenset({"application/xhtml+xml", "text/html"}), 2_000_000),
    "pdf": FetchSpec(frozenset({"application/octet-stream", "application/pdf"}), 25_000_000),
}


def _shown(url: str, purpose: str) -> str:
    """`url` as the trace prints it. A PDF's address comes from a feed's content: its path
    may hold a signed or encoded credential, so only the origin and a digest are printed."""
    return download_ref(url) if purpose == "pdf" else safe_url(url)


@dataclass(frozen=True)
class Fetched:
    url: str
    content_type: str
    body: bytes
    sha256: str
    #: The Content-Type header as it came, charset included: a feed parser wants both.
    declared_type: str = ""

    @property
    def size(self) -> int:
        return len(self.body)


class FetchError(Exception):
    """The fetch did not produce a usable body. `rule` names the check that failed.
    `retry_after_s` is what a 429 or 5xx asked for, when it named a pause."""

    def __init__(self, rule: str, detail: str, retry_after_s: float | None = None) -> None:
        super().__init__(f"{rule}: {detail}")
        self.rule = rule
        self.detail = detail
        self.retry_after_s = retry_after_s


class _Redirect(Exception):
    def __init__(self, location: str) -> None:
        super().__init__(location)
        self.location = location


#: The verifier's numbers, by the table of OpenSSL 1.1 and later (LibreSSL differs in
#: places), for a certificate whose chain to a root the owner trusts is not there, for one
#: made for another host, and for one outside its dates. Anything else is said by its number.
NO_TRUSTED_CHAIN = frozenset({2, 18, 19, 20, 21, 24, 27})
NOT_THIS_HOST = frozenset({62, 64})
NOT_YET_VALID = frozenset({9})
EXPIRED = frozenset({10})


def source_tls_context() -> bool | ssl.SSLContext:
    """Accept the owner's CA settings without inheriting network proxies. A bundle that cannot
    be read raises `OSError`, which names the file or directory that was asked for."""
    cafile = os.environ.get("SSL_CERT_FILE") or None
    capath = os.environ.get("SSL_CERT_DIR") or None
    # `SSL_CERT_DIR` may list directories, separated as paths are on this platform; the
    # loader takes the list, and the list is what it is given. A directory that is not there
    # is accepted by it all the same and only shows later, as a certificate nobody can verify.
    parts = [part for part in (capath or "").split(os.pathsep) if part]
    missing = [part for part in parts if not os.path.isdir(part)]
    if missing:
        raise OSError(f"{os.pathsep.join(missing)}: not a directory")
    # A directory the process cannot search passes that check. OpenSSL opens each hashed
    # certificate in it by name while verifying, and passes over what it cannot reach: the
    # request would go out, verified against another directory of the list, or fail its
    # handshake after a fetch unit was spent. It is refused here instead, where nothing has
    # been sent. Searching is all OpenSSL asks of the directory: it never lists it.
    closed = [part for part in parts if not os.access(part, os.X_OK)]
    if closed:
        raise OSError(f"{os.pathsep.join(closed)}: cannot be searched")
    if not (cafile or capath):
        return True
    try:
        return ssl.create_default_context(cafile=cafile, capath=capath)
    except (OSError, ssl.SSLError) as error:
        raise OSError(f"{cafile or capath}: {error}") from error


def _untrusted(error: BaseException) -> str | None:
    """Why a connection failed on the host's certificate, when it did; None when it failed
    for another reason. The verifier's own message is never repeated: it names the host,
    and a host is not for the trace. The chain of causes is read as Python shows it: what
    an error was raised from, and otherwise its context unless that was suppressed."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, ssl.SSLCertVerificationError):
            code = error.verify_code
            if code in NO_TRUSTED_CHAIN:
                return "the certificate was not signed by anyone the owner trusts"
            if code in NOT_THIS_HOST:
                return "the certificate was not made for this host"
            if code in NOT_YET_VALID:
                return "the certificate is not yet valid"
            if code in EXPIRED:
                return "the certificate has expired"
            return f"the certificate was refused by the verifier ({code})"
        error = _next_in_chain(error)
    return None


def _next_in_chain(error: BaseException) -> BaseException | None:
    """What an error was raised from, and failing that what it was raised inside. A
    suppressed context is respected as Python means it, except for the transport's own
    wrappers: httpcore raises its error over the certificate's with the context suppressed,
    and that context is exactly the certificate (measured: `httpx.ConnectError` raised from
    `httpcore.ConnectError`, which holds the verifier's error as a suppressed context)."""
    if error.__cause__ is not None:
        return error.__cause__
    if error.__suppress_context__ and not type(error).__module__.startswith("httpcore"):
        return None
    return error.__context__


def _untrusting_context() -> ssl.SSLContext:
    """A TLS context that trusts no certificate: a handshake through it never verifies."""
    return ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


#: A transient failure is retried this many attempts in all. The wait doubles after each
#: attempt and never exceeds the cap, so a source that is briefly away is asked again while a
#: source that is down costs at most a few seconds.
RETRY_ATTEMPTS = 3
RETRY_BASE_SECONDS = 0.5
RETRY_CAP_SECONDS = 4.0
RETRY_STATUSES = frozenset({429, *range(500, 600)})


def _transient(error: BaseException) -> str | None:
    """Why this failure may be retried, or None when it may not. A refused certificate, a
    refused host, a wrong type or a 4xx is the answer, not a hiccup."""
    if isinstance(error, FetchError) and error.rule == "status":
        code = error.detail.removeprefix("HTTP ").strip()
        return "status" if code.isdigit() and int(code) in RETRY_STATUSES else None
    if isinstance(error, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)):
        return None if _untrusted(error) is not None else type(error).__name__
    return None


def _retry_after(value: str | None) -> float | None:
    """The pause a 429 or 5xx asked for, in seconds, from a count of seconds or an HTTP date.
    None when it named none or named something that is not a pause."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.UTC)
    # The world's time, not the run's: a server's date says when it will answer, whoever
    # is asking and whenever the run began.
    return max(0.0, (when - dt.datetime.now(dt.UTC)).total_seconds())


def _classify(error: BaseException) -> tuple[str, str]:
    """The rule and the detail a failure is reported under. No secret and no address: the
    type of the error is all that is named."""
    if isinstance(error, FetchError):
        return error.rule, error.detail
    if isinstance(error, ResolutionError):
        return "dns", str(error)
    certificate = _untrusted(error)
    if certificate is not None:
        return "tls", certificate
    return "network", type(error).__name__


class Fetcher:
    """`get` runs one allowlisted request through the run's budget, policy, trace and stop flag."""

    def __init__(
        self,
        run: Run,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        user_agent: str | None = None,
        pin: bool | None = None,
    ) -> None:
        self._run = run
        #: Over a real network the connection goes to the address the policy approved, with
        #: the host's name in the Host header and in the TLS handshake. A host that answers
        #: with a public address and then with a private one is never reached. A transport
        #: that is handed in stands in for the network and sees the URL as it was asked.
        self._pin = transport is None if pin is None else pin
        self._transport = transport
        self._user_agent = user_agent or f"shelfwatch/{__version__}"
        self._client: httpx.AsyncClient | None = None
        #: Why no HTTPS request can be made in this run: the owner's CA bundle could not be read.
        self._tls_error: str | None = None
        #: The URL as the trace names it of the hop a request is on; a cancellation says it.
        self._at: str | None = None

    @property
    def client(self) -> httpx.AsyncClient:
        """The client, made when the first request needs one. The owner's CA bundle is read
        then and not before, so a bundle that cannot be read stops HTTPS alone, and no run
        that asks only plain HTTP sources."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=self._transport,
                follow_redirects=False,
                # No proxy, no cookie and no credential from the environment: where a request
                # goes is decided by the policy alone, and a tunnel would check the certificate
                # against the address instead of the host.
                trust_env=False,
                verify=self._trust(),
                timeout=httpx.Timeout(10.0, read=30.0),
                headers={"User-Agent": self._user_agent},
            )
        return self._client

    def _trust(self) -> bool | ssl.SSLContext:
        """What a real connection trusts. A sandboxed request verifies nothing and reads no
        bundle, so a bad setting cannot stop the demo."""
        if self._transport is not None:
            return True
        try:
            return source_tls_context()
        except (OSError, ssl.SSLError) as error:
            # The bundle the owner named cannot be read. Nothing may then be verified against
            # another store, so HTTPS fails for this run; plain HTTP is not touched.
            self._tls_error = f"the configured CA bundle could not be loaded: {error}"
            return _untrusting_context()

    def _check_tls(self, url: str) -> None:
        """Refuse an HTTPS request while the owner's CA bundle cannot be read. Called before
        the fetch unit is spent and before anything is sent, so such a refusal costs nothing
        that a plain HTTP source could have used."""
        _ = self.client  # the first request is what reads the bundle
        if self._tls_error is not None and urlsplit(url).scheme == "https":
            raise FetchError("tls", self._tls_error)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def get(self, url: str, purpose: str) -> Fetched:
        """One fetch spends one fetch unit per attempt, redirects included, and is retried a
        bounded number of times only when the failure is transient. Each retry waits longer
        than the last, is recorded in the trace, and is charged like a first attempt."""
        run = self._run
        if purpose not in SPECS:
            raise FetchError("purpose", f"{purpose!r} is not one of {sorted(SPECS)}")
        run.control.check()
        run.reserve_fetch()
        spec = SPECS[purpose]
        call_id = uuid.uuid4().hex[:12]
        run.trace.append(
            "agent",
            events.TOOL_CALL,
            tool="fetch.get",
            call_id=call_id,
            target=_shown(url, purpose),
            purpose=purpose,
        )
        attempt = 0
        wait = RETRY_BASE_SECONDS
        while True:
            attempt += 1
            try:
                current, status, content_type, declared_type, body = await self._once(
                    url, purpose, spec, call_id
                )
            except Stopped:
                self._cancelled(call_id, url, purpose)
                raise
            except PolicyDenied as denied:
                self._fail(call_id, denied.decision.rule, denied.decision.detail)
                raise
            except (FetchError, ResolutionError, httpx.HTTPError) as error:
                rule, detail = _classify(error)
                reason = _transient(error)
                # A server that asked for a pause longer than the cap is saying not now: the
                # answer is final, and the two attempts left are not spent on another 429.
                asked = error.retry_after_s if isinstance(error, FetchError) else None
                if asked is not None and asked > RETRY_CAP_SECONDS:
                    reason = None
                if reason is None or attempt >= RETRY_ATTEMPTS:
                    raise self._fail(call_id, rule, detail) from error
                if asked is not None:
                    wait = asked
                try:
                    await run.control.call(asyncio.sleep(wait))
                except Stopped:
                    self._cancelled(call_id, url, purpose)
                    raise
                # The unit is reserved before the retry is on record, so a retry the budget
                # refuses is never announced.
                run.reserve_fetch()
                run.trace.append(
                    "tool",
                    events.FETCH_RETRY,
                    tool="fetch.get",
                    call_id=call_id,
                    target=_shown(url, purpose),
                    attempt=attempt,
                    wait=round(wait, 3),
                    reason=reason,
                )
                wait = min(wait * 2, RETRY_CAP_SECONDS)
                continue
            break
        run.budget.fetch_bytes(len(body))
        digest = hashlib.sha256(body).hexdigest()
        run.trace.append(
            "tool",
            events.TOOL_RESULT,
            call_id=call_id,
            status=status,
            content_type=content_type,
            bytes=len(body),
            sha256=digest,
        )
        return Fetched(
            url=current,
            content_type=content_type,
            body=body,
            sha256=digest,
            declared_type=declared_type,
        )

    async def _once(
        self, url: str, purpose: str, spec: FetchSpec, call_id: str
    ) -> tuple[str, int, str, str, bytes]:
        """One attempt: the allowlist and the address check, then the request, following
        redirects under the policy's limit. Raises without tracing; `get` records the outcome."""
        run = self._run
        current = url
        hops = 0
        while True:
            self._at = _shown(current, purpose)
            try:
                addresses = await run.guard_url(current, _shown(current, purpose))
                self._check_tls(current)
                if hops == 0:
                    run.budget.fetch_started()
                status, content_type, declared_type, body = await run.control.call(
                    self._stream(current, spec, addresses, purpose)
                )
            except _Redirect as redirect:
                hops += 1
                if hops > run.policy.max_redirects:
                    raise FetchError(
                        "redirects", f"more than {run.policy.max_redirects} redirects"
                    ) from None
                following = urljoin(current, redirect.location)
                run.trace.append(
                    "agent",
                    events.FETCH_REDIRECT,
                    **{"from": _shown(current, purpose), "to": _shown(following, purpose)},
                )
                current = following
                continue
            if purpose == "pdf" and not body.startswith(b"%PDF-"):
                raise FetchError("magic", "the body does not start with %PDF-")
            return current, status, content_type, declared_type, body

    async def _stream(
        self, url: str, spec: FetchSpec, addresses: tuple[str, ...], purpose: str
    ) -> tuple[int, str, str, bytes]:
        """GET over one of the approved addresses, trying the next only when the connection
        cannot be made. That includes a certificate the host's name does not verify against:
        the client reports it as a connection failure, and the next address is asked the same
        question, since every handshake checks the host's name and never the address."""
        response = None
        for index, address in enumerate(addresses):
            # Two hosts can share an address. No connection and no cookie is carried from one
            # host's request to another's: both would be authenticated for the first host only.
            self._check_tls(url)
            self.client.cookies.clear()
            request = self._request(url, address)
            try:
                response = await self.client.send(request, stream=True)
                break
            except (httpx.ConnectError, httpx.ConnectTimeout) as error:
                if index == len(addresses) - 1:
                    raise
                self._run.trace.append(
                    "tool",
                    events.FETCH_ADDRESS_RETRY,
                    tool="fetch.get",
                    target=_shown(url, purpose),
                    address=address,
                    reason=type(error).__name__,
                )
        try:
            if response.status_code in REDIRECT_STATUSES:
                raise _Redirect(response.headers.get("location", ""))
            if response.status_code != 200:
                raise FetchError(
                    "status",
                    f"HTTP {response.status_code}",
                    retry_after_s=_retry_after(response.headers.get("retry-after")),
                )
            declared_type = response.headers.get("content-type", "")
            content_type = declared_type.split(";", 1)[0].strip().lower()
            if content_type not in spec.types:
                raise FetchError(
                    "content_type", f"{content_type or 'none'} is not one of {sorted(spec.types)}"
                )
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > spec.max_bytes:
                    raise FetchError("size", f"more than {spec.max_bytes} bytes")
                chunks.append(chunk)
            body = b"".join(chunks)
            if self._run.session is not None:
                self._run.session.source(url, purpose, response.status_code, declared_type, body)
            return response.status_code, content_type, declared_type, body
        finally:
            await response.aclose()
            self.client.cookies.clear()

    def _request(self, url: str, address: str) -> httpx.Request:
        """GET `url` as the trace names it, sent to `address` when the network is real."""
        parts = urlsplit(url)
        if not self._pin:
            return self.client.build_request("GET", url)
        host = _ascii_host(parts.hostname or "")
        netloc = f"[{address}]" if ":" in address else address
        if parts.port is not None:
            netloc += f":{parts.port}"
        pinned = urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))
        # `Connection: close` keeps a connection from being reused for another host on the
        # same address; the handshake and the certificate check use the host's name.
        authority = f"[{host}]" if ":" in host else host
        if parts.port is not None:
            authority += f":{parts.port}"
        request = self.client.build_request(
            "GET", pinned, headers={"Host": authority, "Connection": "close"}
        )
        if parts.scheme == "https":
            request.extensions["sni_hostname"] = host
        return request

    def _cancelled(self, call_id: str, url: str, purpose: str) -> None:
        self._run.trace.append(
            "tool",
            events.TOOL_CANCELLED,
            tool="fetch.get",
            call_id=call_id,
            target=self._at or _shown(url, purpose),
        )

    def _fail(self, call_id: str, rule: str, detail: str) -> FetchError:
        """Trace the failure of this call, then hand back the error to raise."""
        self._run.trace.append(
            "tool", events.TOOL_FAILED, tool="fetch.get", call_id=call_id, rule=rule, detail=detail
        )
        return FetchError(rule, detail)


def _ascii_host(host: str) -> str:
    """The host as it goes on the wire: an internationalized name in its ASCII form."""
    if host.isascii():
        return host
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return host
