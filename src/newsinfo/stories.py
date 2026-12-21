"""記事 → 記事群（同じ内容の記事の束）の判定.

構想書 6章の段階 1〜3:
  1. URL・canonical URL の一致（同じ記事の別 URL）
  2./3. 本文の近似一致（SimHash。通信社配信の転載、軽微な改変、改版）
本文のない記事（見出しのみ）は、正規化した見出しの一致で判定する。
段階 4（埋め込みによる日英をまたぐ判定）は Step 3 で追加する。
"""
from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta

from .util import now_iso

log = logging.getLogger(__name__)

WINDOW_DAYS = 3          # この日数以内に出た記事群とだけ比べる
SIMHASH_BITS = 64
SIMHASH_MAX_DIST = 8     # ハミング距離がこれ以下なら同じ記事群（別の記者が書き直した同じ話題は 20 以上離れる）
MIN_TEXT_CHARS = 200     # 本文がこれより短い記事は SimHash を使わず見出しで比べる
SHINGLE = 4              # 文字 n-gram の長さ（日本語は分かち書きしないので文字単位）
TEXT_LIMIT = 3000        # SimHash に使う本文の先頭文字数（末尾の関連記事・広告の影響を減らす）

_PUNCT = re.compile(r"[\s\W_]+", re.UNICODE)


def normalize(text: str) -> str:
    t = unicodedata.normalize("NFKC", text or "").lower()
    return _PUNCT.sub("", t)


def title_key(title: str | None) -> str | None:
    """見出しの照合用キー。「【速報】」や媒体名の接尾辞を除いて正規化する."""
    if not title:
        return None
    t = re.sub(r"^[【\[][^】\]]{1,10}[】\]]", "", title)
    t = re.sub(r"\s*[|｜\-–—:]\s*[^|｜\-–—:]{1,30}$", "", t)   # 「 | BBC News」「｜日経クロステック」など
    k = normalize(t)
    return k if len(k) >= 8 else None


def simhash(text: str) -> int | None:
    t = normalize(text)[:TEXT_LIMIT]
    if len(t) < MIN_TEXT_CHARS:
        return None
    v = [0] * SIMHASH_BITS
    for i in range(len(t) - SHINGLE + 1):
        h = int.from_bytes(hashlib.blake2b(t[i:i + SHINGLE].encode("utf-8"), digest_size=8).digest(), "big")
        for b in range(SIMHASH_BITS):
            v[b] += 1 if (h >> b) & 1 else -1
    out = 0
    for b in range(SIMHASH_BITS):
        if v[b] > 0:
            out |= 1 << b
    return to_signed(out)


def to_signed(x: int) -> int:
    return x - (1 << 64) if x >= 1 << 63 else x


def hamming(a: int, b: int) -> int:
    return bin((a ^ b) & ((1 << 64) - 1)).count("1")


@dataclass
class StoryStats:
    new_stories: int = 0
    joined: int = 0


def _article_text(conn: sqlite3.Connection, a: sqlite3.Row) -> str:
    v = conn.execute("SELECT body FROM article_versions WHERE article_id=? ORDER BY id DESC LIMIT 1",
                     (a["id"],)).fetchone()
    return v["body"] if v else ""


def assign_stories(conn: sqlite3.Connection, limit: int | None = None) -> StoryStats:
    """まだ記事群に属していない記事を、既存の記事群に加えるか新しい記事群にする.

    本文待ちの記事は本文が取れるまで待つ（見出しのみ・削除済み・取得失敗は見出しで判定する）。
    """
    st = StoryStats()
    rows = conn.execute(
        """SELECT * FROM articles WHERE story_id IS NULL AND status != 'pending'
           ORDER BY COALESCE(published_at, first_seen_at) LIMIT ?""", (limit or -1,)).fetchall()
    for a in rows:
        sid = _find_story(conn, a)
        if sid is None:
            sid = _new_story(conn, a)
            st.new_stories += 1
        else:
            st.joined += 1
        conn.execute("UPDATE articles SET story_id=? WHERE id=?", (sid, a["id"]))
        _refresh_story(conn, sid)
    conn.commit()
    return st


def _when(a: sqlite3.Row) -> str:
    return a["published_at"] or a["first_seen_at"]


def _find_story(conn: sqlite3.Connection, a: sqlite3.Row) -> int | None:
    # 段階 1: URL・canonical の一致
    urls = [u for u in (a["url"], a["canonical_url"]) if u]
    for u in urls:
        r = conn.execute("""SELECT story_id FROM articles WHERE story_id IS NOT NULL AND id != ?
                            AND (url=? OR canonical_url=?) LIMIT 1""", (a["id"], u, u)).fetchone()
        if r:
            return r["story_id"]
    when = datetime.fromisoformat(_when(a))
    lo = (when - timedelta(days=WINDOW_DAYS)).isoformat()
    hi = (when + timedelta(days=WINDOW_DAYS)).isoformat()
    # 段階 2・3: 本文の近似一致
    h = simhash(_article_text(conn, a))
    if h is not None:
        best = None
        for s in conn.execute("""SELECT id, simhash FROM stories WHERE simhash IS NOT NULL
                                 AND last_published_at >= ? AND first_published_at <= ?""", (lo, hi)):
            d = hamming(h, s["simhash"])
            if d <= SIMHASH_MAX_DIST and (best is None or d < best[0]):
                best = (d, s["id"])
        if best:
            return best[1]
    # 本文がない・短い: 見出しの一致
    k = title_key(a["title"])
    if k:
        r = conn.execute("""SELECT id FROM stories WHERE title_key=? AND last_published_at >= ?
                            AND first_published_at <= ? LIMIT 1""", (k, lo, hi)).fetchone()
        if r:
            return r["id"]
    return None


def _new_story(conn: sqlite3.Connection, a: sqlite3.Row) -> int:
    now = now_iso()
    w = _when(a)
    cur = conn.execute(
        """INSERT INTO stories (lead_article_id, title, first_published_at, last_published_at, simhash, title_key,
             created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)""",
        (a["id"], a["title"], w, w, simhash(_article_text(conn, a)), title_key(a["title"]), now, now))
    return cur.lastrowid


def _refresh_story(conn: sqlite3.Connection, story_id: int) -> None:
    """代表記事・期間・件数を付け直す。代表記事は「一次情報源 → 本文あり → 早い順」で選ぶ."""
    rows = conn.execute(
        """SELECT a.*, COALESCE(s.primary_src, 0) AS prim FROM articles a LEFT JOIN sources s ON s.id=a.source_id
           WHERE a.story_id=?""", (story_id,)).fetchall()
    if not rows:
        return
    lead = sorted(rows, key=lambda r: (-r["prim"], 0 if r["status"] in ("ok", "partial") else 1, _when(r)))[0]
    times = sorted(_when(r) for r in rows)
    st = conn.execute("SELECT simhash, title_key FROM stories WHERE id=?", (story_id,)).fetchone()
    h = st["simhash"] if st["simhash"] is not None else simhash(_article_text(conn, lead))
    conn.execute(
        """UPDATE stories SET lead_article_id=?, title=?, first_published_at=?, last_published_at=?, simhash=?,
             title_key=COALESCE(title_key, ?), n_articles=?, n_sources=?, updated_at=? WHERE id=?""",
        (lead["id"], lead["title"], times[0], times[-1], h, title_key(lead["title"]), len(rows),
         len({r["source_id"] for r in rows}), now_iso(), story_id))


def story_text(conn: sqlite3.Connection, story_id: int, limit: int = 4000) -> tuple[str, str]:
    """振り分け用に (見出し, 本文または説明文) を返す。代表記事を優先し、本文がなければ他の記事で補う."""
    st = conn.execute("SELECT * FROM stories WHERE id=?", (story_id,)).fetchone()
    titles: list[str] = []
    body = ""
    for a in conn.execute("""SELECT * FROM articles WHERE story_id=?
                             ORDER BY (id = ?) DESC, COALESCE(published_at, first_seen_at)""",
                          (story_id, st["lead_article_id"])):
        if a["title"] and a["title"] not in titles:
            titles.append(a["title"])
        if not body:
            body = _article_text(conn, a) or a["summary"] or ""
    return " / ".join(titles[:5]), body[:limit]
