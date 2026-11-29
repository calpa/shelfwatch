"""The recorded network for mock mode: real URLs answered from files, no connection opened.

In mock mode the pipeline runs the real code against the responses recorded in
`shelfwatch/fixtures/` through this transport. The manifest maps a URL to a file
and a content type.
Sources the manifest does not know answer 404, as a real site would.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx

RECORDED = Path(__file__).resolve().parent / "fixtures"


def recorded() -> Path:
    """The recorded responses, shipped inside the package so mock mode needs nothing else."""
    return RECORDED


class MockNet(httpx.AsyncBaseTransport):
    def __init__(self, fixtures: Path, manifest: str = "mocknet.json") -> None:
        self.fixtures = fixtures
        data = json.loads((fixtures / manifest).read_text(encoding="utf-8"))
        #: When the answers were taken from the real sources.
        self.recorded_at: str = data.get("recorded_at", "")
        self.rules: list[dict[str, Any]] = data["rules"]
        self.served: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.served.append(url)
        rule = next((rule for rule in self.rules if self._matches(rule, url)), None)
        if rule is None:
            return httpx.Response(404, text=f"not recorded: {url}")
        path = self.fixtures / rule["file"]
        if not path.is_file():
            return httpx.Response(404, text=f"fixture missing: {rule['file']}")
        return httpx.Response(
            200,
            content=path.read_bytes(),
            headers={"content-type": rule.get("content_type", "application/octet-stream")},
        )

    def _matches(self, rule: dict[str, Any], url: str) -> bool:
        kind = rule.get("match", "prefix")
        pattern = rule["url"]
        if kind == "exact":
            return url == pattern
        if kind == "regex":
            return re.fullmatch(pattern, url) is not None
        return url.startswith(pattern)


async def no_lookup(url: str) -> tuple[str, ...]:
    """The resolver of mock mode: every host is a public address, and nothing is asked of DNS."""
    return ("93.184.216.34",)
