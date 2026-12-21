from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from newsinfo.config import Config
from newsinfo.db import connect
from newsinfo.httpclient import HttpClient

FIX = Path(__file__).parent / "fixtures"

SOURCES_YAML = """
sources:
  - id: bbc
    name: BBC News
    kind: broadcaster
    lang: en
    primary: true
    domains: [bbc.co.uk, bbc.com]
    fetch: {interval: 1h, body: true}
    exclude_urls: ["/news/videos/"]
    feeds:
      - {url: "https://feeds.bbci.co.uk/news/world/rss.xml", label: World}
  - id: wire
    name: Example Wire
    kind: wire
    paywall: full
    domains: [example-wire.com]
    fetch: {interval: 1h, body: false}
    feeds:
      - {url: "https://example-wire.com/sitemap-index.xml", type: sitemap}
  - id: note-a
    name: "note: a"
    kind: blog
    url_prefixes: [note.com/author-a]
    feeds: ["https://note.com/author-a/rss"]
"""


def fixture(name: str) -> bytes:
    return (FIX / name).read_bytes()


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    src = tmp_path / "sources.yaml"
    src.write_text(SOURCES_YAML, encoding="utf-8")
    c = Config(data_dir=tmp_path / "data", sources_file=src, domain_delay=0)
    # フィクスチャの記事（2026-12-12）が取り込み対象に入り、2024 年の記事は外れるようにする
    c.max_age_days = (datetime.now(timezone.utc) - datetime(2025, 1, 1, tzinfo=timezone.utc)).days
    return c


@pytest.fixture
def conn(cfg):
    c = connect(cfg.db_path)
    yield c
    c.close()


def mock_client(routes: dict[str, tuple[int, bytes] | bytes]) -> tuple[HttpClient, list[str]]:
    """URL → 応答 の対応で動く HttpClient と、呼ばれた URL の記録を返す."""
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        calls.append(url)
        v = routes.get(url)
        if v is None:
            return httpx.Response(404, content=b"not found")
        code, body = v if isinstance(v, tuple) else (200, v)
        return httpx.Response(code, content=body, headers={"Content-Type": "text/html; charset=utf-8"})

    return HttpClient("test", max_retries=0, backoff_base=0, transport=httpx.MockTransport(handler)), calls
