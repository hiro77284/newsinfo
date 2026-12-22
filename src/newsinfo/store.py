"""記事と版の保存."""
from __future__ import annotations

import sqlite3

from .util import now_iso, sha256, unescape_all


def get_article_id(conn: sqlite3.Connection, url: str) -> int | None:
    r = conn.execute("SELECT id FROM articles WHERE url=? OR canonical_url=?", (url, url)).fetchone()
    return r["id"] if r else None


def insert_article(conn: sqlite3.Connection, *, url: str, source_id: str | None, origin: str,
                   title: str | None = None, summary: str | None = None, published_at: str | None = None,
                   author: str | None = None, lang: str | None = None, kind: str = "article",
                   feed_url: str | None = None, status: str = "pending") -> tuple[int, bool]:
    """記事を登録する。既にあれば (id, False) を返し、空欄だけ埋める."""
    title = unescape_all(title)
    aid = get_article_id(conn, url)
    now = now_iso()
    if aid is not None:
        conn.execute(
            """UPDATE articles SET title=COALESCE(title, ?), summary=COALESCE(summary, ?),
                 published_at=COALESCE(published_at, ?), author=COALESCE(author, ?), lang=COALESCE(lang, ?)
               WHERE id=?""", (title, summary, published_at, author, lang, aid))
        return aid, False
    cur = conn.execute(
        """INSERT INTO articles (url, source_id, kind, lang, title, summary, author, published_at, origin,
             feed_url, status, first_seen_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (url, source_id, kind, lang, title, summary, author, published_at, origin, feed_url, status, now, now))
    return cur.lastrowid, True


def add_version(conn: sqlite3.Connection, article_id: int, *, body: str, origin: str,
                title: str | None = None, raw_path: str | None = None) -> bool:
    """本文の版を追加する。直前の版と同じ内容なら追加しない。追加したら True."""
    h = sha256(body)
    last = conn.execute("SELECT body_hash FROM article_versions WHERE article_id=? ORDER BY id DESC LIMIT 1",
                        (article_id,)).fetchone()
    if last and last["body_hash"] == h:
        return False
    conn.execute(
        """INSERT INTO article_versions (article_id, fetched_at, origin, body_hash, title, body, chars, raw_path)
           VALUES (?,?,?,?,?,?,?,?)""", (article_id, now_iso(), origin, h, title, body, len(body), raw_path))
    return True


def latest_version(conn: sqlite3.Connection, article_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM article_versions WHERE article_id=? ORDER BY id DESC LIMIT 1",
                        (article_id,)).fetchone()
