"""Owned, network-free sources for a judge's disposable library run."""

import asyncio
from io import BytesIO

import httpx
from pypdf import PdfWriter

from shelfwatch.pipeline import Profile

HOST = "127.0.0.1"
ORIGIN = f"http://{HOST}"
PROFILE = Profile((f"{ORIGIN}/feed.xml",), (), ("citations",))

FEED = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>ShelfWatch sandbox</title>
  <id>urn:shelfwatch:sandbox</id>
  <updated>2026-11-28T00:00:00Z</updated>
  <entry>
    <id>urn:shelfwatch:sandbox:paper</id>
    <title>Verifying citations in a reading workflow</title>
    <updated>2026-11-28T00:00:00Z</updated>
    <summary>Verified citations let readers check the source text.
      This is an owned sample.</summary>
    <link rel="related" type="application/pdf" href="http://127.0.0.1/paper.pdf"/>
  </entry>
  <entry>
    <id>urn:shelfwatch:sandbox:unrelated</id>
    <title>Illustrated garden catalogue</title>
    <updated>2026-11-28T00:00:00Z</updated>
    <summary>A catalogue of seasonal plants.</summary>
  </entry>
</feed>
"""


def fixture_pdf() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=300, height=300)
    writer.add_metadata({"/Title": "ShelfWatch sandbox paper"})
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def transport(delay: float = 0) -> httpx.MockTransport:
    """Return only owned fixtures. There is no network fallback."""

    async def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == f"{ORIGIN}/feed.xml":
            return httpx.Response(
                200, content=FEED, headers={"Content-Type": "application/atom+xml"}
            )
        if str(request.url) == f"{ORIGIN}/paper.pdf":
            if delay:
                await asyncio.sleep(delay)
            return httpx.Response(
                200, content=fixture_pdf(), headers={"Content-Type": "application/pdf"}
            )
        return httpx.Response(404)

    return httpx.MockTransport(handle)
