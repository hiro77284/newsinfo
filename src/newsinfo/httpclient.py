"""HTTP取得: 条件付きGET、リトライ（指数バックオフ）、Retry-After 対応（secinfo から流用）."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass

import httpx

log = logging.getLogger(__name__)

RETRY_STATUS = {429, 500, 502, 503, 504}


@dataclass
class FetchResult:
    url: str
    status: int
    content: bytes
    etag: str | None
    last_modified: str | None
    content_type: str | None

    @property
    def not_modified(self) -> bool:
        return self.status == 304


class HttpClient:
    def __init__(self, user_agent: str, timeout: float = 60.0, max_retries: int = 4,
                 backoff_base: float = 5.0, transport: httpx.BaseTransport | None = None):
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.client = httpx.Client(
            headers={"User-Agent": user_agent},
            timeout=httpx.Timeout(timeout, connect=15.0),
            follow_redirects=True,
            transport=transport,
        )

    def close(self) -> None:
        self.client.close()

    def get(self, url: str, *, params: dict | None = None, headers: dict | None = None,
            etag: str | None = None, last_modified: str | None = None) -> FetchResult:
        h = dict(headers or {})
        if etag:
            h["If-None-Match"] = etag
        if last_modified:
            h["If-Modified-Since"] = last_modified
        attempt = 0
        while True:
            attempt += 1
            try:
                r = self.client.get(url, params=params, headers=h)
            except httpx.TransportError as e:
                if attempt > self.max_retries:
                    raise
                wait = self.backoff_base * 2 ** (attempt - 1)
                log.warning("GET %s failed (%s); retry in %.0fs", url, e, wait)
                time.sleep(wait)
                continue
            if r.status_code in RETRY_STATUS and attempt <= self.max_retries:
                wait = self._retry_after(r) or self.backoff_base * 2 ** (attempt - 1)
                log.warning("GET %s -> %s; retry in %.0fs", url, r.status_code, wait)
                time.sleep(wait)
                continue
            if r.status_code != 304:
                r.raise_for_status()
            return FetchResult(
                url=str(r.url), status=r.status_code, content=r.content,
                etag=r.headers.get("ETag"), last_modified=r.headers.get("Last-Modified"),
                content_type=r.headers.get("Content-Type"),
            )

    @staticmethod
    def _retry_after(r: httpx.Response) -> float | None:
        v = r.headers.get("Retry-After")
        if v and v.isdigit():
            return min(float(v), 300.0)
        return None
