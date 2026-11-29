"""Trust that only the owner's CA bundle gives, over a real handshake.

The certificate is made for the test by the `openssl` on the machine: no key and no
certificate is kept in the repository. A local TLS server on the loopback interface
answers one PDF, and the fetcher goes to it with a real client.
"""

import asyncio
import json
import os
import shutil
import ssl
import subprocess
from pathlib import Path

import pytest

from shelfwatch import events
from shelfwatch.config import Settings
from shelfwatch.fetch import Fetcher, FetchError
from shelfwatch.run import Run

OPENSSL = shutil.which("openssl")
pytestmark = pytest.mark.skipif(OPENSSL is None, reason="openssl is not installed")
PDF = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
UNTRUSTED = "not signed by anyone the owner trusts"


def certificate(
    folder: Path, name: str, *, names: str = "DNS:localhost,IP:127.0.0.1"
) -> tuple[Path, Path]:
    """A certificate for the names given, signed by itself, and its key, made now."""
    key, cert = folder / f"{name}.key", folder / f"{name}.pem"
    subprocess.run(
        [
            OPENSSL,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "2",
            "-subj",
            "/CN=localhost",
            "-addext",
            f"subjectAltName={names}",
        ],
        check=True,
        capture_output=True,
    )
    return cert, key


@pytest.fixture(scope="module")
def roots(tmp_path_factory) -> dict[str, Path]:
    """One certificate the owner will trust, another made the same way, a directory that
    holds the first under the name OpenSSL looks for, and an empty directory."""
    folder = tmp_path_factory.mktemp("roots")
    cert, key = certificate(folder, "trusted")
    other, _ = certificate(folder, "other")
    named, named_key = certificate(folder, "named", names="DNS:localhost")
    hashed = folder / "hashed"
    hashed.mkdir()
    digest = subprocess.run(
        [OPENSSL, "x509", "-subject_hash", "-noout", "-in", str(cert)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    shutil.copy(cert, hashed / f"{digest}.0")
    empty = folder / "empty"
    empty.mkdir()
    return {
        "cert": cert,
        "key": key,
        "other": other,
        "named": named,
        "named_key": named_key,
        "hashed": hashed,
        "empty": empty,
    }


def attempt(
    settings: Settings, cert: Path, key: Path, *, host: str = "localhost"
) -> tuple[bytes | None, FetchError | None, Run, int]:
    """One PDF asked of a local TLS server, by `host`: what came back or why nothing did,
    the run, and how many handshakes the server finished."""
    handshakes = 0

    async def loopback(url: str) -> tuple[str, ...]:
        return ("127.0.0.1",)

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal handshakes
        handshakes += 1
        try:
            await reader.readuntil(b"\r\n\r\n")
            head = (
                "HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\n"
                f"Content-Length: {len(PDF)}\r\nConnection: close\r\n\r\n"
            ).encode()
            writer.write(head + PDF)
            await writer.drain()
        finally:
            writer.close()

    async def scenario():
        server = await asyncio.start_server(answer, "127.0.0.1", 0, ssl=context)
        port = server.sockets[0].getsockname()[1]
        try:
            async with Run(
                settings, allowed_hosts={host}, allow_loopback=True, resolver=loopback
            ) as run:
                fetcher = Fetcher(run)
                try:
                    got = await fetcher.get(f"https://{host}:{port}/paper.pdf", "pdf")
                    return got.body, None, run
                except FetchError as error:
                    return None, error, run
                finally:
                    await fetcher.aclose()
        finally:
            server.close()
            await server.wait_closed()

    body, error, run = asyncio.run(scenario())
    return body, error, run, handshakes


def failed(run: Run) -> list[str]:
    text = run.trace.path.read_text(encoding="utf-8")
    rows = [json.loads(line) for line in text.split("\n")[:-1]]
    return [row["data"]["rule"] for row in rows if row["event"] == events.TOOL_FAILED]


def settings_for(
    monkeypatch, roots: dict[str, Path], setting: str | None, value: str | None
) -> None:
    """The owner's CA settings as one case names them: the other setting is unset."""
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    if setting is not None:
        places = os.pathsep.join(str(roots[part]) for part in value.split(":"))
        monkeypatch.setenv(setting, places)


@pytest.mark.parametrize(
    "setting, value, trusted",
    [
        ("SSL_CERT_FILE", "cert", True),
        ("SSL_CERT_FILE", "other", False),
        (None, None, False),
        ("SSL_CERT_DIR", "empty", False),
        ("SSL_CERT_DIR", "empty:hashed", True),
    ],
    ids=[
        "the certificate's file",
        "another certificate's file",
        "no setting",
        "a directory without it",
        "the second directory of a list",
    ],
)
def test_a_handshake_trusts_only_what_the_owner_configured(
    tmp_path, monkeypatch, roots, setting, value, trusted
):
    """Which trust store the client is given was tested; the trust itself was not. A real
    handshake is made here against a certificate only the configured bundle signs, with the
    bundle named by each setting alone, and by the second directory of a list."""
    settings_for(monkeypatch, roots, setting, value)
    body, error, run, handshakes = attempt(Settings.load({}, tmp_path), roots["cert"], roots["key"])
    assert handshakes == (1 if trusted else 0)
    if trusted:
        assert error is None and body == PDF
    else:
        assert error is not None and error.rule == "tls" and UNTRUSTED in error.detail
        assert failed(run) == ["tls"]
        assert "localhost" not in error.detail and "127.0.0.1" not in error.detail


@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root searches any directory")
def test_a_ca_directory_that_cannot_be_searched_refuses_the_request_before_it_is_sent(
    tmp_path, monkeypatch, roots
):
    """`SSL_CERT_DIR=/root:/etc/ssl/certs` under a service user: the first directory is
    there, and OpenSSL looks inside it only while verifying. The request went out, verified
    against another directory of the list, or failed its handshake after a fetch unit was
    spent."""
    closed = tmp_path / "closed"
    closed.mkdir()
    closed.chmod(0)
    try:
        settings_for(monkeypatch, roots, None, None)
        monkeypatch.setenv("SSL_CERT_DIR", os.pathsep.join([str(closed), str(roots["hashed"])]))
        settings = Settings.load({"RUN_MAX_FETCHES": "1"}, tmp_path)
        body, error, run, handshakes = attempt(settings, roots["cert"], roots["key"])
    finally:
        closed.chmod(0o700)
    assert handshakes == 0 and body is None
    assert error is not None and error.rule == "tls" and "cannot be searched" in error.detail
    assert run.budget.fetches == 0 and failed(run) == ["tls"]


def test_a_ca_directory_that_can_be_searched_but_not_listed_is_enough(tmp_path, monkeypatch, roots):
    """OpenSSL opens each hashed certificate of an `SSL_CERT_DIR` directory by name and
    never lists the directory: one the process may search and not read (mode 0100) is
    enough for it. It was refused as if it could not be searched."""
    searched = roots["hashed"]
    searched.chmod(0o111)
    try:
        settings_for(monkeypatch, roots, "SSL_CERT_DIR", "hashed")
        body, error, _run, handshakes = attempt(
            Settings.load({}, tmp_path), roots["cert"], roots["key"]
        )
    finally:
        searched.chmod(0o700)
    assert handshakes == 1 and error is None and body == PDF


def test_a_trusted_certificate_made_for_another_host_is_refused_as_such(
    tmp_path, monkeypatch, roots
):
    """The certificate was trusted and made for `localhost` alone; the request went to the
    same server by its address. That is a hostname mismatch, and it was reported as a
    certificate nobody trusts, with the verifier's message, which names the host."""
    settings_for(monkeypatch, roots, "SSL_CERT_FILE", "named")
    body, error, run, handshakes = attempt(
        Settings.load({}, tmp_path), roots["named"], roots["named_key"], host="127.0.0.1"
    )
    assert handshakes == 0 and body is None
    assert error.rule == "tls" and error.detail == "the certificate was not made for this host"
    assert failed(run) == ["tls"]
    assert "localhost" not in run.trace.path.read_text(encoding="utf-8")
