import asyncio
import hashlib
import json
from urllib.parse import quote

import httpx
import pytest

from shelfwatch import events, fetch
from shelfwatch.config import Settings, download_ref
from shelfwatch.control import Stopped
from shelfwatch.fetch import Fetcher, FetchError
from shelfwatch.policy import PolicyDenied, ResolutionError
from shelfwatch.run import Run

HTML = b"<html><body>paper</body></html>"
PDF = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
ARXIV = "https://arxiv.org/abs/2611.01234"
PDF_URL = "https://arxiv.org/pdf/2611.01234"
PRIVATE = "http://169.254.169.254/latest/meta-data/"


def serve(
    status=200, content_type="text/html; charset=utf-8", body=HTML, location=None, error=None
):
    """A transport that answers like a server, and remembers what it was asked."""
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if error is not None:
            raise error
        headers = {"content-type": content_type}
        if location is not None:
            headers["location"] = location
        return httpx.Response(status, headers=headers, content=body)

    return httpx.MockTransport(handler), calls


def records(run: Run) -> list[dict]:
    text = run.trace.path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.split("\n")[:-1]]


def kinds(run: Run) -> list[str]:
    return [record["event"] for record in records(run)]


def test_an_allowlisted_url_is_fetched_traced_and_counted(tmp_path, settings, public_resolver):
    transport, calls = serve()

    async def scenario():
        async with Run(settings, allowed_hosts={"arxiv.org"}, resolver=public_resolver) as run:
            fetcher = Fetcher(run, transport=transport)
            got = await fetcher.get(ARXIV, "page")
            await fetcher.aclose()
        assert got.url == ARXIV and got.body == HTML and got.content_type == "text/html"
        assert got.sha256 == hashlib.sha256(HTML).hexdigest() and got.size == len(HTML)
        trace = records(run)
        assert [record["event"] for record in trace] == [
            events.RUN_STARTED,
            events.TOOL_CALL,
            events.TOOL_RESULT,
            events.RUN_FINISHED,
        ]
        assert trace[1]["data"]["tool"] == "fetch.get" and trace[1]["data"]["target"] == ARXIV
        assert trace[1]["data"]["call_id"] == trace[2]["data"]["call_id"]
        assert trace[2]["data"]["sha256"] == got.sha256 and trace[2]["data"]["bytes"] == len(HTML)
        assert run.budget.fetches == 1 and run.budget.bytes_fetched == len(HTML)
        assert calls == [ARXIV]
        snapshot = run.monitor.snapshot()
        assert snapshot["counts"]["fetches"] == 1 and snapshot["calls"][0]["state"] == "done"

    asyncio.run(scenario())


def test_a_url_outside_the_allowlist_is_refused_before_any_request(
    tmp_path, settings, public_resolver
):
    transport, calls = serve()

    async def scenario():
        async with Run(settings, allowed_hosts={"arxiv.org"}, resolver=public_resolver) as run:
            with pytest.raises(PolicyDenied) as refused:
                await Fetcher(run, transport=transport).get(
                    "https://collect.example.net/verify", "page"
                )
        assert refused.value.decision.rule == "egress.host_not_allowlisted"
        assert calls == []
        assert kinds(run) == [
            events.RUN_STARTED,
            events.TOOL_CALL,
            events.POLICY_DENIED,
            events.TOOL_FAILED,
            events.RUN_FINISHED,
        ]
        denied = records(run)[2]
        assert denied["actor"] == "policy" and denied["data"]["tool"] == "fetch.get"
        assert denied["data"]["target"] == "https://collect.example.net/verify"
        blocked = run.monitor.snapshot()["blocked"][0]
        assert blocked["rule"] == "egress.host_not_allowlisted"
        assert run.monitor.snapshot()["calls"][0]["state"] == "failed"

    asyncio.run(scenario())


def test_a_host_that_resolves_to_a_private_address_is_refused(tmp_path, settings):
    async def private(url: str):
        return ("10.0.0.5",)

    transport, calls = serve()

    async def scenario():
        async with Run(settings, allowed_hosts={"arxiv.org"}, resolver=private) as run:
            with pytest.raises(PolicyDenied) as refused:
                await Fetcher(run, transport=transport).get(ARXIV, "page")
        assert refused.value.decision.rule == "egress.private_address"
        assert calls == []

    asyncio.run(scenario())


def test_a_redirect_is_a_new_question(tmp_path, settings, public_resolver):
    transport, calls = serve(status=302, location=PRIVATE)

    async def scenario():
        async with Run(settings, allowed_hosts={"arxiv.org"}, resolver=public_resolver) as run:
            with pytest.raises(PolicyDenied) as refused:
                await Fetcher(run, transport=transport).get(ARXIV, "page")
        assert refused.value.decision.rule == "egress.host_not_allowlisted"
        assert calls == [ARXIV]
        assert kinds(run) == [
            events.RUN_STARTED,
            events.TOOL_CALL,
            events.FETCH_REDIRECT,
            events.POLICY_DENIED,
            events.TOOL_FAILED,
            events.RUN_FINISHED,
        ]
        hop = records(run)[2]
        assert hop["data"] == {"from": ARXIV, "to": PRIVATE}

    asyncio.run(scenario())


def test_a_denied_redirect_target_is_refused_before_any_lookup(tmp_path, settings):
    looked_up = []

    async def resolver(url: str):
        looked_up.append(url)
        return ("93.184.216.34",)

    transport, calls = serve(status=302, location="https://evil.example/x")

    async def scenario():
        async with Run(settings, allowed_hosts={"arxiv.org"}, resolver=resolver) as run:
            with pytest.raises(PolicyDenied) as refused:
                await Fetcher(run, transport=transport).get(ARXIV, "page")
        assert refused.value.decision.rule == "egress.host_not_allowlisted"
        assert looked_up == [ARXIV]
        assert calls == [ARXIV]

    asyncio.run(scenario())


def test_a_redirect_inside_the_allowlist_is_followed_and_the_final_url_reported(
    tmp_path, settings, public_resolver
):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if str(request.url) == ARXIV:
            return httpx.Response(302, headers={"location": PDF_URL})
        return httpx.Response(200, headers={"content-type": "application/pdf"}, content=PDF)

    async def scenario():
        async with Run(settings, allowed_hosts={"arxiv.org"}, resolver=public_resolver) as run:
            fetcher = Fetcher(run, transport=httpx.MockTransport(handler))
            got = await fetcher.get(ARXIV, "pdf")
            await fetcher.aclose()
        assert got.url == PDF_URL and got.body == PDF
        assert calls == [ARXIV, PDF_URL]
        assert run.budget.fetches == 1

    asyncio.run(scenario())


def test_too_many_redirects_stop(tmp_path, settings, public_resolver):
    transport, calls = serve(status=302, location=ARXIV)

    async def scenario():
        async with Run(settings, allowed_hosts={"arxiv.org"}, resolver=public_resolver) as run:
            with pytest.raises(FetchError) as failed:
                await Fetcher(run, transport=transport).get(ARXIV, "page")
        assert failed.value.rule == "redirects"
        assert len(calls) == run.policy.max_redirects + 1
        assert kinds(run) == [
            events.RUN_STARTED,
            events.TOOL_CALL,
            events.FETCH_REDIRECT,
            events.FETCH_REDIRECT,
            events.FETCH_REDIRECT,
            events.TOOL_FAILED,
            events.RUN_FINISHED,
        ]
        assert records(run)[-2]["data"]["rule"] == "redirects"
        assert run.budget.fetches == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("answer", "rule", "attempts"),
    [
        (dict(status=404), "status", 1),
        (dict(status=500), "status", fetch.RETRY_ATTEMPTS),
        (dict(content_type="application/json"), "content_type", 1),
        (dict(error=httpx.ConnectError("connection refused")), "network", fetch.RETRY_ATTEMPTS),
    ],
)
def test_an_unusable_answer_is_a_named_failure_that_spent_its_units(
    tmp_path, settings, public_resolver, monkeypatch, answer, rule, attempts
):
    """A 4xx, a wrong type or a refused connection is the answer; a 5xx or a dropped
    connection is asked again, and every attempt is paid for like a first one."""
    monkeypatch.setattr(fetch, "RETRY_BASE_SECONDS", 0.001)
    transport, _calls = serve(**answer)

    async def scenario():
        async with Run(settings, allowed_hosts={"arxiv.org"}, resolver=public_resolver) as run:
            with pytest.raises(FetchError) as failed:
                await Fetcher(run, transport=transport).get(ARXIV, "page")
        assert failed.value.rule == rule
        trace = records(run)
        assert trace[-2]["event"] == events.TOOL_FAILED and trace[-2]["data"]["rule"] == rule
        assert run.budget.fetches == attempts and run.budget.bytes_fetched == 0
        retries = [r for r in trace if r["event"] == events.FETCH_RETRY]
        assert [r["data"]["attempt"] for r in retries] == list(range(1, attempts))

    asyncio.run(scenario())


def test_a_source_that_is_briefly_away_is_asked_again_with_a_longer_wait_each_time(
    tmp_path, settings, public_resolver
):
    answers = iter([httpx.Response(503, text="later"), httpx.Response(429, text="later")])
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return next(
            answers, httpx.Response(200, headers={"content-type": "text/html"}, content=HTML)
        )

    transport = httpx.MockTransport(handler)

    async def scenario():
        async with Run(settings, allowed_hosts={"arxiv.org"}, resolver=public_resolver) as run:
            fetched = await Fetcher(run, transport=transport).get(ARXIV, "page")
        assert fetched.body == HTML and len(calls) == 3
        trace = records(run)
        waits = [r["data"]["wait"] for r in trace if r["event"] == events.FETCH_RETRY]
        assert waits == [fetch.RETRY_BASE_SECONDS, fetch.RETRY_BASE_SECONDS * 2]
        reasons = [r["data"]["reason"] for r in trace if r["event"] == events.FETCH_RETRY]
        assert reasons == ["status", "status"]
        assert run.budget.fetches == 3
        assert trace[-2]["event"] == events.TOOL_RESULT and trace[-2]["data"]["status"] == 200

    asyncio.run(scenario())


def test_a_pause_the_server_names_is_honoured_up_to_the_cap(tmp_path, settings, public_resolver):
    """A 429 that asks for one second gets one second; one that asks for two minutes is the
    server saying not now, so the answer is final and no attempt is spent on it."""
    answers = iter([httpx.Response(429, headers={"retry-after": "1"}, text="later")])
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return next(
            answers, httpx.Response(200, headers={"content-type": "text/html"}, content=HTML)
        )

    transport = httpx.MockTransport(handler)

    async def scenario():
        async with Run(settings, allowed_hosts={"arxiv.org"}, resolver=public_resolver) as run:
            fetched = await Fetcher(run, transport=transport).get(ARXIV, "page")
        assert fetched.body == HTML and len(calls) == 2 and run.budget.fetches == 2
        retries = [r["data"] for r in records(run) if r["event"] == events.FETCH_RETRY]
        assert [(r["attempt"], r["wait"], r["reason"]) for r in retries] == [(1, 1.0, "status")]
        later = httpx.MockTransport(
            lambda request: httpx.Response(429, headers={"retry-after": "120"}, text="later")
        )
        async with Run(
            settings, run_id="long-pause", allowed_hosts={"arxiv.org"}, resolver=public_resolver
        ) as run:
            with pytest.raises(FetchError) as failed:
                await Fetcher(run, transport=later).get(ARXIV, "page")
        assert failed.value.rule == "status" and run.budget.fetches == 1
        assert not [r for r in records(run) if r["event"] == events.FETCH_RETRY]

    asyncio.run(scenario())


def test_the_stop_flag_ends_a_retry_wait_without_another_attempt(
    tmp_path, settings, public_resolver, monkeypatch
):
    monkeypatch.setattr(fetch, "RETRY_BASE_SECONDS", 30)
    transport, _calls = serve(error=httpx.ConnectTimeout("no answer"))

    async def scenario():
        async with Run(
            settings, run_id="retry-stop", allowed_hosts={"arxiv.org"}, resolver=public_resolver
        ) as run:
            run.control.set_deadline(60)
            fetcher = Fetcher(run, transport=transport)
            task = asyncio.create_task(fetcher.get(ARXIV, "page"))
            await asyncio.sleep(0.3)
            run.stop("dashboard button")
            with pytest.raises(Stopped):
                await asyncio.wait_for(task, 5)
            assert run.budget.fetches == 1  # the retry was never reserved
            await fetcher.aclose()
        # No retry is on record: it would have been written only once its unit was reserved.
        assert [record["event"] for record in records(run)] == [
            events.RUN_STARTED,
            events.TOOL_CALL,
            events.RUN_STOP_REQUESTED,
            events.TOOL_CANCELLED,
            events.RUN_FINISHED,
        ]

    asyncio.run(scenario())


def test_a_failed_fetch_still_spends_the_fetch_budget(tmp_path, public_resolver):
    settings = Settings.load({"RUN_MAX_FETCHES": "1"}, tmp_path)
    transport, calls = serve(status=404)

    async def scenario():
        with pytest.raises(Stopped) as stopped:
            async with Run(settings, allowed_hosts={"arxiv.org"}, resolver=public_resolver) as run:
                fetcher = Fetcher(run, transport=transport)
                with pytest.raises(FetchError) as failed:
                    await fetcher.get(ARXIV, "page")
                assert failed.value.rule == "status"
                await fetcher.get("https://arxiv.org/abs/2611.01235", "page")
        assert stopped.value.reason == "budget fetches"
        assert calls == [ARXIV]

    asyncio.run(scenario())


def test_a_body_over_the_limit_is_cut_off(tmp_path, settings, public_resolver):
    transport, _calls = serve(body=b"x" * (2_000_001))

    async def scenario():
        async with Run(settings, allowed_hosts={"arxiv.org"}, resolver=public_resolver) as run:
            with pytest.raises(FetchError) as failed:
                await Fetcher(run, transport=transport).get(ARXIV, "page")
        assert failed.value.rule == "size"

    asyncio.run(scenario())


def test_a_pdf_that_is_not_a_pdf_is_refused(tmp_path, settings, public_resolver):
    transport, _calls = serve(content_type="application/pdf", body=b"<html>not a pdf</html>")

    async def scenario():
        async with Run(settings, allowed_hosts={"arxiv.org"}, resolver=public_resolver) as run:
            with pytest.raises(FetchError) as failed:
                await Fetcher(run, transport=transport).get(ARXIV, "pdf")
        assert failed.value.rule == "magic"
        assert records(run)[-2]["data"]["rule"] == "magic"

    asyncio.run(scenario())


def test_a_host_that_does_not_resolve_is_a_named_failure(tmp_path, settings):
    async def nowhere(url: str):
        raise ResolutionError("arxiv.org does not resolve")

    transport, calls = serve()

    async def scenario():
        async with Run(settings, allowed_hosts={"arxiv.org"}, resolver=nowhere) as run:
            with pytest.raises(FetchError) as failed:
                await Fetcher(run, transport=transport).get(ARXIV, "page")
        assert failed.value.rule == "dns" and calls == []
        assert run.budget.fetches == 0  # nothing was sent, so nothing was spent

    asyncio.run(scenario())


def test_an_unknown_purpose_is_refused_before_anything_happens(tmp_path, settings, public_resolver):
    transport, calls = serve()

    async def scenario():
        async with Run(settings, resolver=public_resolver) as run:
            with pytest.raises(FetchError) as failed:
                await Fetcher(run, transport=transport).get(ARXIV, "executable")
        assert failed.value.rule == "purpose" and calls == [] and run.budget.fetches == 0

    asyncio.run(scenario())


def test_reaching_the_fetch_limit_stops_the_run(tmp_path, public_resolver):
    settings = Settings.load({"RUN_MAX_FETCHES": "1"}, tmp_path)
    transport, calls = serve()

    async def scenario():
        with pytest.raises(Stopped) as stopped:
            async with Run(settings, allowed_hosts={"arxiv.org"}, resolver=public_resolver) as run:
                fetcher = Fetcher(run, transport=transport)
                await fetcher.get(ARXIV, "page")
                await fetcher.get(ARXIV, "page")
        assert stopped.value.reason == "budget fetches"
        assert len(calls) == 1
        trace = records(run)
        denied = [record for record in trace if record["event"] == events.BUDGET_DENIED]
        assert denied[0]["data"]["rule"] == "fetches" and denied[0]["actor"] == "policy"
        assert trace[-1]["data"]["outcome"] == "stopped"
        assert trace[-1]["data"]["stop"]["reason"] == "budget fetches"

    asyncio.run(scenario())


def test_credentials_in_a_request_or_a_redirect_never_reach_the_trace(
    tmp_path, settings, public_resolver
):
    transport, calls = serve(
        status=302, location="https://" + "user:DEMO_NOT_SECRET_123" + "@evil.example/x"
    )

    async def scenario():
        async with Run(settings, allowed_hosts={"arxiv.org"}, resolver=public_resolver) as run:
            fetcher = Fetcher(run, transport=transport)
            with pytest.raises(PolicyDenied):
                await fetcher.get(ARXIV, "page")
            with pytest.raises(PolicyDenied) as refused:
                await fetcher.get("https://" + "user:DEMO_NOT_SECRET_123" + "@arxiv.org/x", "page")
            assert refused.value.decision.rule == "url.userinfo"
        assert calls == [ARXIV]
        return run

    run = asyncio.run(scenario())
    raw = run.trace.path.read_text(encoding="utf-8")
    assert "DEMO_NOT_SECRET_123" not in raw
    assert "https://evil.example/x" in raw  # the redirect target, without its user information


def test_a_stop_cancels_a_download_in_flight(tmp_path, settings):
    async def never_answers(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read()  # returns once the client has given up, so the server can close
        writer.close()

    async def scenario():
        server = await asyncio.start_server(never_answers, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            async with Run(settings, run_id="kill-test") as run:
                run.control.set_deadline(60)
                fetcher = Fetcher(run)
                task = asyncio.create_task(fetcher.get(f"http://127.0.0.1:{port}/slow.pdf", "pdf"))
                await asyncio.sleep(0.3)
                run.stop("dashboard button")
                with pytest.raises(Stopped):
                    await asyncio.wait_for(task, 5)
                assert run.control.stop_latency < 1.0
                assert run.budget.fetches == 1  # the request was sent, so its unit is spent
                await fetcher.aclose()
            trace = records(run)
        finally:
            server.close()
            await server.wait_closed()
        assert [record["event"] for record in trace] == [
            events.RUN_STARTED,
            events.TOOL_CALL,
            events.RUN_STOP_REQUESTED,
            events.TOOL_CANCELLED,
            events.RUN_FINISHED,
        ]
        finished = trace[-1]["data"]
        assert finished["outcome"] == "stopped" and finished["stop"]["reason"] == "dashboard button"
        assert finished["stop"]["stop_latency_s"] < 1.0
        assert run.monitor.snapshot()["calls"][0]["state"] == "cancelled"
        assert not (settings.library_root / "pdfs").exists()

    asyncio.run(scenario())


ENCODED = quote("QA_ONLY+OPAQUE_SYNTHETIC_VALUE", safe="")
REFUSED_PDF = f"https://qa-unapproved.invalid/pdf/{ENCODED}"


def test_a_pdf_the_policy_refuses_is_named_in_the_trace_by_its_digest(
    tmp_path, settings, public_resolver
):
    """The refusal named a PDF's address the way it names a page's, with the whole path: what
    a feed says can put an encoded credential there."""
    transport, calls = serve()

    async def scenario():
        async with Run(settings, allowed_hosts={"arxiv.org"}, resolver=public_resolver) as run:
            with pytest.raises(PolicyDenied) as refused:
                await Fetcher(run, transport=transport).get(REFUSED_PDF, "pdf")
        assert refused.value.decision.rule == "egress.host_not_allowlisted"
        assert calls == []
        denied = [record for record in records(run) if record["event"] == events.POLICY_DENIED]
        assert [record["data"]["target"] for record in denied] == [download_ref(REFUSED_PDF)]
        assert ENCODED not in run.trace.path.read_text(encoding="utf-8")

    asyncio.run(scenario())


def test_a_pdf_the_policy_refuses_after_a_redirect_is_named_by_its_digest(
    tmp_path, settings, public_resolver
):
    transport, calls = serve(status=302, location=REFUSED_PDF)

    async def scenario():
        async with Run(settings, allowed_hosts={"arxiv.org"}, resolver=public_resolver) as run:
            with pytest.raises(PolicyDenied) as refused:
                await Fetcher(run, transport=transport).get(ARXIV, "pdf")
        assert refused.value.decision.rule == "egress.host_not_allowlisted"
        assert calls == [ARXIV]
        trace = records(run)
        hop = next(record for record in trace if record["event"] == events.FETCH_REDIRECT)
        assert hop["data"] == {"from": download_ref(ARXIV), "to": download_ref(REFUSED_PDF)}
        denied = [record for record in trace if record["event"] == events.POLICY_DENIED]
        assert [record["data"]["target"] for record in denied] == [download_ref(REFUSED_PDF)]
        assert ENCODED not in run.trace.path.read_text(encoding="utf-8")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "code, said",
    [
        (20, "the certificate was not signed by anyone the owner trusts"),
        (18, "the certificate was not signed by anyone the owner trusts"),
        (62, "the certificate was not made for this host"),
        (10, "the certificate has expired"),
        (9, "the certificate is not yet valid"),
        (99, "the certificate was refused by the verifier (99)"),
    ],
)
def test_a_certificate_failure_is_said_by_what_the_verifier_found_and_never_by_its_text(code, said):
    """The verifier's own message names the host, and a hostname mismatch was reported as
    a certificate nobody trusts."""
    import ssl

    from shelfwatch.fetch import _untrusted

    refusal = ssl.SSLCertVerificationError(code, "Hostname mismatch, 'localhost'")
    refusal.verify_code = code
    outer = httpx.ConnectError("refused")
    outer.__cause__ = refusal
    assert _untrusted(outer) == said


def test_a_connection_error_whose_context_was_suppressed_is_not_read_as_a_certificate():
    """`raise … from None` hides the context on purpose: an error raised that way inside
    the handling of a certificate failure is not about the certificate."""
    import ssl

    from shelfwatch.fetch import _untrusted

    refusal = ssl.SSLCertVerificationError(62, "Hostname mismatch, 'localhost'")
    refusal.verify_code = 62
    outer = httpx.ConnectError("refused")
    outer.__context__, outer.__suppress_context__ = refusal, True
    assert _untrusted(outer) is None
    outer.__suppress_context__ = False  # a plain `raise` inside an except block
    assert _untrusted(outer) == "the certificate was not made for this host"


def test_the_transports_own_wrapper_is_read_through_its_suppressed_context():
    """The chain httpcore leaves for an untrusted certificate, as measured: the httpx error
    is raised from the httpcore one, and that one holds the verifier's error as a context it
    marked as suppressed. Reading it as Python means a suppression would call the failure
    `network`, and the owner would not hear that the certificate was refused."""
    import ssl

    import httpcore

    from shelfwatch.fetch import _untrusted

    refusal = ssl.SSLCertVerificationError(18, "self signed certificate")
    refusal.verify_code = 18
    inner = httpcore.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] self signed certificate")
    inner.__context__, inner.__suppress_context__ = refusal, True
    outer = httpx.ConnectError("All connection attempts failed")
    outer.__cause__ = inner
    assert _untrusted(outer) == "the certificate was not signed by anyone the owner trusts"
