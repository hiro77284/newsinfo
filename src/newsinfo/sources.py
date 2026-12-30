"""情報源台帳（sources.yaml）の読み込みと DB への同期、URL からの情報源の判定."""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .urls import domain_candidates, host_of, registrable_domain
from .util import now_iso

KINDS = {"wire", "newspaper", "broadcaster", "gov", "company", "blog", "sns", "unknown", "other"}
PAYWALL = {"none", "partial", "full"}


@dataclass
class FeedDef:
    url: str
    type: str = "rss"          # rss（RSS/Atom/RDF 自動判別）/ sitemap（ニュースサイトマップ）/ links（一覧ページ）
    label: str | None = None
    enabled: bool = True
    options: dict = field(default_factory=dict)   # links の link_pattern / date_pattern、skip_urls


@dataclass
class SourceDef:
    id: str
    name: str
    kind: str = "unknown"
    lang: str | None = None
    primary: bool = False
    reliability: str | None = None
    paywall: str = "none"
    fetch_body: bool = True
    fetch_manual: bool = True  # 画面の「本文を取得」で取りに行けるか（サーバからの取得を断るサイトは False）
    interval_min: int = 60
    domains: list[str] = field(default_factory=list)       # example.com（サブドメインも含む）
    url_prefixes: list[str] = field(default_factory=list)  # note.com/someone のようにパスで区別する場合
    feeds: list[FeedDef] = field(default_factory=list)
    notes: str | None = None
    enabled: bool = True
    exclude_urls: list[str] = field(default_factory=list)   # 本文を取りに行かない URL（正規表現）


def _interval(v) -> int:
    """'30m' / '1h' / '1d' / 数値（分）を分に直す."""
    if v is None:
        return 60
    if isinstance(v, (int, float)):
        return int(v)
    m = re.fullmatch(r"\s*(\d+)\s*([mhd]?)\s*", str(v))
    if not m:
        raise ValueError(f"interval の形式が不正です: {v!r}（例: 30m, 1h, 1d）")
    n, unit = int(m.group(1)), m.group(2) or "m"
    return n * {"m": 1, "h": 60, "d": 1440}[unit]


def load_sources(path: Path) -> list[SourceDef]:
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    out: list[SourceDef] = []
    seen: set[str] = set()
    for i, s in enumerate(raw.get("sources") or []):
        sid = str(s.get("id") or "").strip()
        if not sid:
            raise ValueError(f"sources[{i}] に id がありません")
        if sid in seen:
            raise ValueError(f"情報源 id が重複しています: {sid}")
        seen.add(sid)
        kind = s.get("kind", "unknown")
        if kind not in KINDS:
            raise ValueError(f"{sid}: kind が不正です: {kind}（{', '.join(sorted(KINDS))}）")
        paywall = s.get("paywall", "none")
        if paywall not in PAYWALL:
            raise ValueError(f"{sid}: paywall が不正です: {paywall}")
        fetch = s.get("fetch") or {}
        feeds = []
        for fd in s.get("feeds") or []:
            if isinstance(fd, str):
                fd = {"url": fd}
            typ = fd.get("type", "rss")
            if typ not in ("rss", "sitemap", "links"):
                raise ValueError(f"{sid}: feeds の type が不正です: {typ}（rss / sitemap / links）")
            opts = {k: fd[k] for k in ("link_pattern", "date_pattern") if fd.get(k)}
            if typ == "links" and "link_pattern" not in opts:
                raise ValueError(f"{sid}: type: links のフィードには link_pattern が必要です（{fd['url']}）")
            for k, v in opts.items():
                try:
                    re.compile(v)
                except re.error as e:
                    raise ValueError(f"{sid}: {k} の正規表現が不正です: {v!r}（{e}）") from e
            skip = _patterns(sid, fd.get("skip_urls"), "skip_urls")
            if skip:
                opts["skip_urls"] = skip
            feeds.append(FeedDef(url=fd["url"], type=typ, label=fd.get("label"),
                                 enabled=bool(fd.get("enabled", True)), options=opts))
        out.append(SourceDef(
            id=sid, name=s.get("name") or sid, kind=kind, lang=s.get("lang"),
            primary=bool(s.get("primary", False)), reliability=s.get("reliability"),
            paywall=paywall, fetch_body=bool(fetch.get("body", True)),
            fetch_manual=bool(fetch.get("manual", True)),
            interval_min=_interval(fetch.get("interval")),
            domains=[d.lower().removeprefix("www.") for d in s.get("domains") or []],
            url_prefixes=[p.lower().removeprefix("https://").removeprefix("http://").removeprefix("www.").rstrip("/")
                          for p in s.get("url_prefixes") or []],
            feeds=feeds, notes=s.get("notes"), enabled=bool(s.get("enabled", True)),
            exclude_urls=_patterns(sid, s.get("exclude_urls")),
        ))
    return out


def _patterns(sid: str, v, key: str = "exclude_urls") -> list[str]:
    out = []
    for p in [v] if isinstance(v, str) else v or []:
        try:
            re.compile(p)
        except re.error as e:
            raise ValueError(f"{sid}: {key} の正規表現が不正です: {p!r}（{e}）") from e
        out.append(p)
    return out


def sync_sources(conn: sqlite3.Connection, defs: list[SourceDef]) -> None:
    """台帳の内容を DB に反映する。台帳から消えた情報源・フィードは無効にする（記事は残す）."""
    now = now_iso()
    ids = {d.id for d in defs}
    for d in defs:
        conn.execute(
            """INSERT INTO sources (id, name, kind, lang, primary_src, reliability, paywall, fetch_body, fetch_manual,
                 interval_min, notes, exclude_urls, auto, enabled, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?)
               ON CONFLICT(id) DO UPDATE SET name=excluded.name, kind=excluded.kind, lang=excluded.lang,
                 primary_src=excluded.primary_src, reliability=excluded.reliability, paywall=excluded.paywall,
                 fetch_body=excluded.fetch_body, fetch_manual=excluded.fetch_manual, interval_min=excluded.interval_min, notes=excluded.notes,
                 exclude_urls=excluded.exclude_urls,
                 auto=0, enabled=excluded.enabled, updated_at=excluded.updated_at""",
            (d.id, d.name, d.kind, d.lang, int(d.primary), d.reliability, d.paywall, int(d.fetch_body),
             int(d.fetch_manual),
             d.interval_min, d.notes, json.dumps(d.exclude_urls) if d.exclude_urls else None,
             int(d.enabled), now, now))
        keys = d.domains + d.url_prefixes
        # 台帳で消した domains・url_prefixes は、DB からも消す（残ると、そのドメインの記事がこの情報源のままになる）
        conn.execute(f"DELETE FROM source_domains WHERE source_id=? AND domain NOT IN ({','.join('?' * len(keys))})",
                     (d.id, *keys))
        for key in keys:
            conn.execute("INSERT INTO source_domains (domain, source_id) VALUES (?,?) "
                         "ON CONFLICT(domain) DO UPDATE SET source_id=excluded.source_id", (key, d.id))
        for fd in d.feeds:
            conn.execute(
                """INSERT INTO feeds (url, source_id, type, label, enabled, options) VALUES (?,?,?,?,?,?)
                   ON CONFLICT(url) DO UPDATE SET source_id=excluded.source_id, type=excluded.type,
                     label=excluded.label, enabled=excluded.enabled, options=excluded.options""",
                (fd.url, d.id, fd.type, fd.label, int(fd.enabled and d.enabled),
                 json.dumps(fd.options, ensure_ascii=False) if fd.options else None))
    # 台帳から消えたもの
    feed_urls = {fd.url for d in defs for fd in d.feeds}
    for r in conn.execute("SELECT url FROM feeds").fetchall():
        if r["url"] not in feed_urls:
            conn.execute("UPDATE feeds SET enabled=0 WHERE url=?", (r["url"],))
    for r in conn.execute("SELECT id FROM sources WHERE auto=0").fetchall():
        if r["id"] not in ids:
            conn.execute("UPDATE sources SET enabled=0 WHERE id=?", (r["id"],))
    conn.commit()


def lookup_source(conn: sqlite3.Connection, url: str) -> str | None:
    """URL の情報源 id を返す。パスの前方一致（note.com/著者）→ ドメイン（親ドメインも順に）の順で探す."""
    host = host_of(url)
    path = url.split(host, 1)[-1].split("?", 1)[0].strip("/").lower()
    segs = [s for s in path.split("/") if s]
    keys = [host + "/" + "/".join(segs[:i]) for i in range(min(len(segs), 3), 0, -1)]
    keys += domain_candidates(host)
    for k in keys:
        r = conn.execute("SELECT source_id FROM source_domains WHERE domain=?", (k,)).fetchone()
        if r:
            return r["source_id"]
    return None


def feed_article_source(conn: sqlite3.Connection, url: str, feed_source: str) -> str:
    """フィードで見つけた記事の情報源を返す.

    台帳に domains・url_prefixes の合う情報源があればそれ、なければフィードの情報源にする。自動登録しただけの
    情報源（auto:<ドメイン>）より、フィードの情報源を優先する（記事の URL から著者が分からないサイトのため）。
    """
    sid = lookup_source(conn, url)
    return feed_source if sid is None or sid.startswith("auto:") else sid


def resolve_source(conn: sqlite3.Connection, url: str, kind: str = "unknown", name: str | None = None) -> str:
    """URL の情報源を返す。台帳になければ 'auto:<ドメイン>' として自動登録する（未分類）."""
    sid = lookup_source(conn, url)
    if sid:
        return sid
    dom = registrable_domain(host_of(url))
    sid = f"auto:{dom}"
    now = now_iso()
    conn.execute(
        "INSERT OR IGNORE INTO sources (id, name, kind, auto, created_at, updated_at) VALUES (?,?,?,1,?,?)",
        (sid, name or dom, kind, now, now))
    conn.execute("INSERT OR IGNORE INTO source_domains (domain, source_id) VALUES (?,?)", (dom, sid))
    return sid


def ensure_sns_source(conn: sqlite3.Connection, platform: str, author_name: str, handle: str | None) -> str:
    """SNS 投稿者を情報源として登録する（sns:<platform>:<handle or name>）."""
    key = (handle or author_name).lstrip("@").strip()
    sid = f"sns:{platform}:{key}"
    now = now_iso()
    conn.execute(
        "INSERT OR IGNORE INTO sources (id, name, kind, auto, created_at, updated_at) VALUES (?,?,'sns',1,?,?)",
        (sid, author_name, now, now))
    return sid
