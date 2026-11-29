"""Record the answers mock mode replays. Run by hand, once; the agent never runs it.

    .venv/bin/python scripts/record_fixtures.py [--contact you@example.com]

It asks the real sources named in profile.example.toml, at exactly the addresses
the agent asks them, and writes what came back under shelfwatch/fixtures/:

    recorded/arxiv.xml         the arXiv API answer, cut to the entries kept
    recorded/pdf-<id>.pdf      the PDF of an entry that was kept
    recorded/feed-<name>.xml   each feed, cut to its newest items
    recorded/page-<name>.html  each call-for-papers page
    mocknet.json               which URL answers with which file

arXiv's API does not state a paper's license; its abstract page does. An entry
is kept, and its PDF recorded, only when that page names a Creative Commons
Attribution or ShareAlike license, which lets the PDF be redistributed. Every
other entry is left out of the recording, so that nothing is redistributed
without its license and no entry in mock mode lacks its PDF.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin

import feedparser
import httpx

from shelfwatch import __version__
from shelfwatch.profile import Profile, Source, arxiv_url
from shelfwatch.profile import load as load_profile
from shelfwatch.trace import utc_now

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "shelfwatch" / "fixtures"
RECORDED = FIXTURES / "recorded"
REDIRECTS = {301, 302, 303, 307, 308}
#: arXiv asks for one request every three seconds.
ARXIV_HOSTS = {"arxiv.org", "export.arxiv.org", "rss.arxiv.org"}
PAUSE_S = 3.5
REDISTRIBUTABLE = ("creativecommons.org/licenses/by/", "creativecommons.org/licenses/by-sa/")
LICENSE = re.compile(r"""https?://(?:creativecommons\.org|arxiv\.org/licenses)/[^\s"'<>]+""")
MAX_PDF_BYTES = 2_000_000
KEEP = 8
FEED_KEEP = 15


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument(
        "--contact", default="", help="the contact sent to arXiv; the profile's when empty"
    )
    args = parser.parse_args(argv)
    profile = load_profile(ROOT / "profile.example.toml")
    if profile.arxiv is None:
        raise SystemExit("profile.example.toml names no arXiv source")
    agent = f"shelfwatch/{__version__} ({args.contact or profile.contact})"
    with httpx.Client(
        headers={"User-Agent": agent}, timeout=httpx.Timeout(30, read=120), follow_redirects=False
    ) as client:
        return record(client, profile)


def record(client: httpx.Client, profile: Profile) -> int:
    """A recording is replaced whole, never added to: an old answer must not linger."""
    RECORDED.mkdir(parents=True, exist_ok=True)
    for old in RECORDED.iterdir():
        old.unlink()
    manifest = {
        "recorded_at": utc_now(),
        "note": "Real answers of the sources in profile.example.toml, recorded by hand with "
        "scripts/record_fixtures.py. See README.md next to this file.",
        "files": {},
        "rules": [],
    }
    _arxiv(client, arxiv_url(profile), manifest)
    for source in profile.feeds:
        _feed(client, source, manifest)
    for source in profile.deadline_sources:
        _page(client, source, manifest)
    (FIXTURES / "mocknet.json").write_text(
        json.dumps(manifest, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    total = sum(entry["bytes"] for entry in manifest["files"].values())
    print(f"recorded {len(manifest['files'])} files, {total / 1e6:.1f} MB, in {RECORDED}")
    return 0


def _arxiv(client: httpx.Client, url: str, manifest: dict) -> None:
    final, response = _get(client, url)
    text = response.text
    pdf_links = _pdf_links(feedparser.parse(text))
    blocks = re.findall(r"<entry>[\s\S]*?</entry>", text)
    kept, left_out = [], 0
    for block in blocks:
        if len(kept) >= KEEP:
            break
        identifier = re.search(r"<id>https?://arxiv\.org/abs/([^<]+)</id>", block).group(1)
        pdf_url = _https(pdf_links.get(identifier) or f"https://arxiv.org/pdf/{identifier}")
        license_url = _license(client, f"https://arxiv.org/abs/{identifier}")
        if not license_url.startswith(REDISTRIBUTABLE):
            print(f"left out {identifier}: license {license_url or 'not stated'}")
            left_out += 1
            continue
        name = f"pdf-{identifier}.pdf"
        saved = _pdf(client, pdf_url, RECORDED / name)
        if saved is None:
            left_out += 1
            continue
        manifest["files"][f"recorded/{name}"] = {
            "url": pdf_url,
            "bytes": saved[0],
            "sha256": saved[1],
            "license": "https://" + license_url,
        }
        manifest["rules"].append(_rule(pdf_url, f"recorded/{name}", "application/pdf"))
        kept.append(block)
        print(f"kept {identifier}: {saved[0] / 1e6:.1f} MB, {license_url}")
    if not kept:
        raise SystemExit("no entry could be kept; nothing was recorded")
    head, tail = text[: text.index(blocks[0])], text[text.rindex(blocks[-1]) + len(blocks[-1]) :]
    _write(
        "arxiv.xml", (head + "".join(kept) + tail).encode("utf-8"), url, final, response, manifest
    )
    manifest["arxiv"] = {
        "answered": len(blocks),
        "kept": len(kept),
        "left_out": left_out,
        "why": "an entry is kept only when its abstract page states a Creative Commons "
        "Attribution or ShareAlike license and its PDF is under 2 MB",
    }


def _feed(client: httpx.Client, source: Source, manifest: dict) -> None:
    url = source.url
    final, response = _get(client, url)
    text = response.text
    blocks: list[str] = []
    for tag in ("item", "entry"):
        blocks = re.findall(rf"<{tag}>[\s\S]*?</{tag}>", text)
        if blocks:
            break
    cut = ""
    if len(blocks) > FEED_KEEP:
        head = text[: text.index(blocks[0])]
        tail = text[text.rindex(blocks[-1]) + len(blocks[-1]) :]
        text = head + "".join(blocks[:FEED_KEEP]) + tail
        cut = f", cut to its newest {FEED_KEEP} of {len(blocks)} items"
    name = f"feed-{_slug(source.name)}.xml"
    _write(name, text.encode("utf-8"), url, final, response, manifest)
    print(f"recorded {name}{cut}")


def _page(client: httpx.Client, source: Source, manifest: dict) -> None:
    final, response = _get(client, source.url)
    name = f"page-{_slug(source.name)}.html"
    _write(name, response.content, source.url, final, response, manifest)
    print(f"recorded {name}, {len(response.content) / 1e3:.0f} KB")


# -- one request, by hand, so that the final address is known ---------------


def _get(client: httpx.Client, url: str) -> tuple[str, httpx.Response]:
    """GET without following redirects by itself: each hop is logged, and three are allowed."""
    _pause(url)
    for _hop in range(4):
        response = client.get(url)
        if response.status_code not in REDIRECTS:
            break
        url = urljoin(url, response.headers.get("location", ""))
        print(f"redirect {response.status_code} to {url}")
        _pause(url)
    else:
        raise SystemExit("too many redirects")
    response.raise_for_status()
    return url, response


def _pause(url: str) -> None:
    if httpx.URL(url).host in ARXIV_HOSTS:
        time.sleep(PAUSE_S)


def _license(client: httpx.Client, abs_url: str) -> str:
    """The license the abstract page states, without its scheme; empty when it states none."""
    found = LICENSE.search(_get(client, abs_url)[1].text)
    return found.group(0).split("://", 1)[1].rstrip("/") if found else ""


def _pdf(client: httpx.Client, url: str, path: Path) -> tuple[int, str] | None:
    """The PDF saved under `path` when it is small enough: (bytes, sha256), or None."""
    _pause(url)
    with client.stream("GET", url) as response:
        if response.status_code != 200:
            print(f"left out {path.name}: PDF answered {response.status_code}")
            return None
        chunks, size = [], 0
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > MAX_PDF_BYTES:
                print(f"left out {path.name}: larger than {MAX_PDF_BYTES} bytes")
                return None
            chunks.append(chunk)
    data = b"".join(chunks)
    if not data.startswith(b"%PDF"):
        print(f"left out {path.name}: not a PDF")
        return None
    path.write_bytes(data)
    return len(data), hashlib.sha256(data).hexdigest()


def _write(
    name: str, data: bytes, url: str, final: str, response: httpx.Response, manifest: dict
) -> None:
    (RECORDED / name).write_bytes(data)
    content_type = response.headers.get("content-type", "application/octet-stream")
    manifest["files"][f"recorded/{name}"] = {
        "url": final,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "content_type": content_type,
    }
    manifest["rules"].append(_rule(url, f"recorded/{name}", content_type))


def _rule(url: str, file: str, content_type: str) -> dict:
    return {"url": url, "match": "exact", "file": file, "content_type": content_type}


def _pdf_links(parsed: feedparser.FeedParserDict) -> dict[str, str]:
    links = {}
    for entry in parsed.entries:
        identifier = entry.get("id", "").rsplit("/abs/", 1)[-1]
        for link in entry.get("links", []):
            if link.get("title") == "pdf" and link.get("href"):
                links[identifier] = link["href"]
    return links


def _https(url: str) -> str:
    return re.sub(r"^http://", "https://", url)


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-") or "source"


if __name__ == "__main__":
    sys.exit(main())
