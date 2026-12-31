"""収集の実行: フィード取得 → 記事登録 → 本文取得."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

from . import extract as ex
from .config import Config
from .feeds import FeedParseError, SitemapIndex, parse_any, parse_sitemap, split_skipped
from .httpclient import HttpClient
from .rawstore import RawStore
from .sources import feed_article_source
from .store import add_version, insert_article
from .urls import canon_url, host_of
from .util import now_iso, unescape_all

log = logging.getLogger(__name__)

MAX_CHILD_SITEMAPS = 2   # サイトマップのインデックスから辿る子の数（新しいものが先頭にある前提）


class DomainThrottle:
    """同じドメインへの連続アクセスに間隔をあける."""

    def __init__(self, delay: float, sleep=time.sleep, clock=time.monotonic):
        self.delay = delay
        self.last: dict[str, float] = {}
        self.sleep = sleep
        self.clock = clock

    def wait(self, url: str) -> None:
        h = host_of(url)
        t = self.last.get(h)
        if t is not None:
            rest = self.delay - (self.clock() - t)
            if rest > 0:
                self.sleep(rest)
        self.last[h] = self.clock()


@dataclass
class CollectStats:
    feeds_ok: int = 0
    feeds_failed: int = 0
    feeds_skipped: int = 0
    new_articles: int = 0
    bodies_ok: int = 0
    bodies_partial: int = 0
    bodies_failed: int = 0
    errors: list[str] = field(default_factory=list)


def make_client(cfg: Config, transport: httpx.BaseTransport | None = None) -> HttpClient:
    h = cfg.http or {}
    return HttpClient(cfg.user_agent, timeout=float(h.get("timeout", 30)), max_retries=int(h.get("max_retries", 2)),
                      backoff_base=float(h.get("backoff_base", 5)), transport=transport)


def exclude_patterns(conn: sqlite3.Connection, source_id: str) -> list[re.Pattern]:
    r = conn.execute("SELECT exclude_urls FROM sources WHERE id=?", (source_id,)).fetchone()
    if not r or not r["exclude_urls"]:
        return []
    return [re.compile(p) for p in json.loads(r["exclude_urls"])]


def fetch_block(conn: sqlite3.Connection, source_id: str | None, url: str) -> tuple[str, str] | None:
    """人の操作でも本文を取りに行かない記事なら、(種類, 画面に出す理由) を返す。種類は site（サイト全体）か page."""
    r = conn.execute("SELECT fetch_manual FROM sources WHERE id=?", (source_id,)).fetchone()
    if r and not r["fetch_manual"]:      # 台帳で fetch.manual: false
        return "site", "サーバからの取得を断るサイトなので、本文を取りに行けません"
    if any(p.search(url) for p in exclude_patterns(conn, source_id or "")):     # 台帳の exclude_urls
        return "page", "動画・ライブ更新など、本文のないページなので取りに行きません"
    return None


def _due(last_attempt: str | None, interval_min: int, now: datetime) -> bool:
    if not last_attempt:
        return True
    # タイマーの揺れで1回飛ばさないよう、間隔の 9 割を過ぎたら取りに行く
    return datetime.fromisoformat(last_attempt) + timedelta(minutes=interval_min * 0.9) <= now


def collect_feeds(conn: sqlite3.Connection, cfg: Config, client: HttpClient, throttle: DomainThrottle,
                  stats: CollectStats, source_ids: list[str] | None = None, force: bool = False) -> None:
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=cfg.max_age_days)).isoformat()
    future = (now + timedelta(hours=1)).isoformat()
    q = """SELECT f.*, s.interval_min, s.fetch_body, s.lang AS src_lang FROM feeds f
           JOIN sources s ON s.id=f.source_id WHERE f.enabled=1 AND s.enabled=1"""
    # 以前の取り込みで未来の日時のまま入った記事も直す
    conn.execute("UPDATE articles SET published_at=NULL WHERE published_at > ?", (future,))
    rows = conn.execute(q).fetchall()
    for f in rows:
        if source_ids and f["source_id"] not in source_ids:
            continue
        if not force and not _due(f["last_attempt"], f["interval_min"], now):
            stats.feeds_skipped += 1
            continue
        try:
            items, etag, lastmod = _fetch_feed(client, throttle, f, force)
        except (httpx.HTTPError, FeedParseError) as e:
            stats.feeds_failed += 1
            msg = f"{f['source_id']} {f['url']}: {e}"
            stats.errors.append(msg)
            log.warning("フィード取得失敗 %s", msg)
            conn.execute("UPDATE feeds SET last_attempt=?, last_error=?, fail_count=fail_count+1 WHERE url=?",
                         (now_iso(), str(e)[:500], f["url"]))
            conn.commit()
            continue
        if items is None:   # 304 Not Modified
            conn.execute("UPDATE feeds SET last_attempt=?, last_success=?, last_error=NULL, fail_count=0 WHERE url=?",
                         (now_iso(), now_iso(), f["url"]))
            stats.feeds_ok += 1
            conn.commit()
            continue
        n_new = n_old = n_future = 0
        excludes = exclude_patterns(conn, f["source_id"])
        kept, n_skip = split_skipped(items, json.loads(f["options"]) if f["options"] else None)
        for it in kept:
            if not it.url:
                continue
            if it.published_at and it.published_at < cutoff:
                n_old += 1
                continue
            if it.published_at and it.published_at > future:
                # 未来の日時（フィード側の時差の誤りなど）は信用せず、見つけた時刻を公開日時とする
                it.published_at = None
                n_future += 1
            url = canon_url(it.url)
            sid = feed_article_source(conn, url, f["source_id"])
            status = "pending" if f["fetch_body"] else "headline"
            if any(p.search(url) for p in excludes):
                status = "headline"   # 動画ページなど本文のないページは見出しだけ残す
            aid, new = insert_article(conn, url=url, source_id=sid, origin="sitemap" if f["type"] == "sitemap" else "feed",
                                      title=it.title, summary=it.summary, published_at=it.published_at,
                                      author=it.author, lang=it.lang or f["src_lang"], feed_url=f["url"], status=status)
            if not new:
                # 先に手動で登録されて「未分類の情報源」になっていた記事は、フィードの情報源に直す
                conn.execute("UPDATE articles SET source_id=? WHERE id=? AND source_id LIKE 'auto:%'", (sid, aid))
                # フィードも記録し、テーマの feeds: で付くよう振り分け直しの対象にする
                if conn.execute("UPDATE articles SET feed_url=? WHERE id=? AND feed_url IS NULL",
                                (f["url"], aid)).rowcount:
                    conn.execute("""UPDATE stories SET matched_at=NULL
                                    WHERE id=(SELECT story_id FROM articles WHERE id=?)""", (aid,))
            n_new += new
        stats.new_articles += n_new
        stats.feeds_ok += 1
        conn.execute("""UPDATE feeds SET last_attempt=?, last_success=?, last_error=NULL, fail_count=0, last_items=?,
                          etag=?, last_modified=? WHERE url=?""",
                     (now_iso(), now_iso(), len(items), etag, lastmod, f["url"]))
        conn.commit()
        log.info("%s %s: %d件（新規 %d%s%s%s）", f["source_id"], f["label"] or f["url"], len(items), n_new,
                 f"、取り込まないもの {n_skip}" if n_skip else "",
                 f"、{cfg.max_age_days}日より古いもの {n_old}" if n_old else "",
                 f"、未来の日時 {n_future}（見つけた時刻で登録）" if n_future else "")


def _fetch_feed(client: HttpClient, throttle: DomainThrottle, f: sqlite3.Row, force: bool):
    """フィードを取得して (FeedItem の一覧, ETag, Last-Modified) を返す。304 なら一覧は None."""
    throttle.wait(f["url"])
    r = client.get(f["url"], etag=None if force else f["etag"], last_modified=None if force else f["last_modified"])
    if r.not_modified:
        return None, None, None
    if f["type"] == "sitemap":
        res = parse_sitemap(r.content)
        if isinstance(res, SitemapIndex):
            items = []
            for child in res.urls[:MAX_CHILD_SITEMAPS]:
                throttle.wait(child)
                cr = client.get(child)
                sub = parse_sitemap(cr.content)
                if isinstance(sub, list):
                    items.extend(sub)
            res = items
    else:
        opts = json.loads(f["options"]) if f["options"] else None
        res = parse_any(r.content, f["type"], r.url, opts)
    return res, r.etag, r.last_modified


def fetch_bodies(conn: sqlite3.Connection, cfg: Config, client: HttpClient, throttle: DomainThrottle,
                 stats: CollectStats, raw: RawStore, limit: int | None = None,
                 article_ids: list[int] | None = None) -> None:
    """本文が未取得（または失敗して再試行回数が残っている）記事の本文を取りに行く."""
    if article_ids:
        rows = conn.execute(f"SELECT a.*, s.paywall FROM articles a LEFT JOIN sources s ON s.id=a.source_id "
                            f"WHERE a.id IN ({','.join('?' * len(article_ids))})", article_ids).fetchall()
    else:
        rows = conn.execute(
            """SELECT a.*, s.paywall FROM articles a LEFT JOIN sources s ON s.id=a.source_id
               WHERE a.discarded_at IS NULL AND (a.status='pending' OR (a.status='failed' AND a.fetch_attempts < ?))
               ORDER BY COALESCE(a.published_at, a.first_seen_at) DESC LIMIT ?""",
            (cfg.max_body_attempts, limit or cfg.max_bodies)).fetchall()
    excludes: dict[str, list[re.Pattern]] = {}
    for a in rows:
        sid = a["source_id"] or ""
        if sid not in excludes:
            excludes[sid] = exclude_patterns(conn, sid)
        if not article_ids and any(p.search(a["url"]) for p in excludes[sid]):
            # 台帳で除外した URL（動画ページなど）。以前に登録された分も見出しだけにする
            conn.execute("UPDATE articles SET status='headline', updated_at=? WHERE id=?", (now_iso(), a["id"]))
            conn.commit()
            continue
        fetch_one_body(conn, cfg, client, throttle, stats, raw, a)
        conn.commit()


def fetch_one_body(conn, cfg, client, throttle, stats, raw, a, origin: str = "auto") -> None:
    throttle.wait(a["url"])
    try:
        r = client.get(a["url"])
    except httpx.HTTPStatusError as e:
        code = e.response.status_code
        if code in (404, 410):
            conn.execute("UPDATE articles SET status='deleted', last_fetched_at=?, fetch_error=?, updated_at=? WHERE id=?",
                         (now_iso(), f"HTTP {code}", now_iso(), a["id"]))
        else:
            _fail(conn, a, f"HTTP {code}")
        stats.bodies_failed += 1
        return
    except httpx.HTTPError as e:
        _fail(conn, a, str(e)[:300])
        stats.bodies_failed += 1
        return
    save_page(conn, cfg, raw, a, r.content, r.content_type, origin=origin, stats=stats)


def save_page(conn, cfg: Config, raw: RawStore, a, content: bytes, content_type: str | None,
              origin: str, stats: CollectStats | None = None) -> str:
    """取得（または送られてきた）HTML を保存して本文を抽出し、記事の状態を更新する。新しい状態を返す.

    ブラウザから送られたもの（origin=browser）は、本文を取り出せない・既にある全文より短い（ログインが切れて
    いたなど）ときに、いまの状態と本文を変えずに 'kept' を返す。
    """
    keep = origin == "browser" and a["status"] in ("ok", "partial", "headline")
    rel, _ = raw.save(a["source_id"] or "unknown", content, "html")
    html_text = ex.decode_html(content, content_type)
    try:
        x = ex.extract(html_text, a["url"])
    except Exception as e:  # 抽出ライブラリの想定外の例外で収集全体を止めない
        log.exception("本文抽出に失敗: %s", a["url"])
        if keep:
            return "kept"
        _fail(conn, a, f"抽出失敗: {e}"[:300])
        if stats:
            stats.bodies_failed += 1
        return "failed"
    status = "ok" if len(x.body) >= cfg.min_body_chars else "partial"
    if keep and (not x.body or (a["status"] == "ok" and status != "ok")):
        return "kept"
    if not x.body:
        _fail(conn, a, "本文が見つからない")
        if stats:
            stats.bodies_failed += 1
        return "failed"
    add_version(conn, a["id"], body=x.body, origin=origin, title=x.title, raw_path=rel)
    canonical = canon_url(x.canonical_url) if x.canonical_url else None
    if canonical == a["url"]:
        canonical = None
    conn.execute(
        """UPDATE articles SET status=?, title=COALESCE(title, ?), author=COALESCE(author, ?),
             published_at=COALESCE(published_at, ?), lang=COALESCE(lang, ?), credit=COALESCE(?, credit),
             canonical_url=COALESCE(?, canonical_url), fetch_attempts=fetch_attempts+1, fetch_error=NULL,
             last_fetched_at=?, updated_at=? WHERE id=?""",
        (status, unescape_all(x.title), x.author, x.published_at, x.lang, x.credit, canonical, now_iso(), now_iso(), a["id"]))
    if stats:
        if status == "ok":
            stats.bodies_ok += 1
        else:
            stats.bodies_partial += 1
    return status


def _fail(conn, a, msg: str) -> None:
    conn.execute("""UPDATE articles SET status='failed', fetch_attempts=fetch_attempts+1, fetch_error=?,
                    last_fetched_at=?, updated_at=? WHERE id=?""", (msg, now_iso(), now_iso(), a["id"]))
