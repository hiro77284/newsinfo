"""記事 → 記事群（同じ内容の記事の束）の判定.

構想書 6章の段階 1〜3:
  1. URL・canonical URL の一致（同じ記事の別 URL）
  2./3. 本文の近似一致（SimHash。通信社配信の転載、軽微な改変、改版）
本文のない記事（見出しのみ）は、正規化した見出しの一致で判定する。
段階 4（埋め込みによる日英をまたぐ判定）は merge_by_embedding（LLM の処理の後に動く）。
"""
from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .util import now_iso

log = logging.getLogger(__name__)

WINDOW_DAYS = 3          # この日数以内に出た記事群とだけ比べる
SIMHASH_BITS = 64
SIMHASH_MAX_DIST = 8     # ハミング距離がこれ以下なら同じ記事群（別の記者が書き直した同じ話題は 20 以上離れる）
MIN_TEXT_CHARS = 200     # 本文がこれより短い記事は SimHash を使わず見出しで比べる
SHINGLE = 4              # 文字 n-gram の長さ（日本語は分かち書きしないので文字単位）
TITLE_MAX = 300          # 手で付ける見出しの長さの上限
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
    破棄した記事は対象にしない。破棄した記事が別の URL でフィードに出てきたら、それも破棄する。
    """
    st = StoryStats()
    rows = conn.execute(
        """SELECT * FROM articles WHERE story_id IS NULL AND status != 'pending' AND discarded_at IS NULL
           ORDER BY COALESCE(published_at, first_seen_at) LIMIT ?""", (limit or -1,)).fetchall()
    for a in rows:
        if a["origin"] in ("feed", "sitemap") and _discard_same_url(conn, a):
            continue
        sid, how = _find_story(conn, a)
        if sid is None:
            sid, how = _new_story(conn, a), "new"
            st.new_stories += 1
        else:
            st.joined += 1
        conn.execute("UPDATE articles SET story_id=?, story_match=? WHERE id=?", (sid, how, a["id"]))
        refresh_story(conn, sid)
    conn.commit()
    return st


def _discard_same_url(conn: sqlite3.Connection, a: sqlite3.Row) -> bool:
    for u in (a["url"], a["canonical_url"]):
        r = conn.execute("""SELECT discarded_story_id FROM articles WHERE discarded_at IS NOT NULL AND id != ?
                            AND (url=? OR canonical_url=?) LIMIT 1""", (a["id"], u, u)).fetchone() if u else None
        if r:
            conn.execute("UPDATE articles SET discarded_at=?, discarded_story_id=? WHERE id=?",
                         (now_iso(), r["discarded_story_id"], a["id"]))
            return True
    return False


def _when(a: sqlite3.Row) -> str:
    return a["published_at"] or a["first_seen_at"]


def _find_story(conn: sqlite3.Connection, a: sqlite3.Row) -> tuple[int | None, str | None]:
    # 段階 1: URL・canonical の一致
    urls = [u for u in (a["url"], a["canonical_url"]) if u]
    for u in urls:
        r = conn.execute("""SELECT story_id FROM articles WHERE story_id IS NOT NULL AND id != ?
                            AND (url=? OR canonical_url=?) LIMIT 1""", (a["id"], u, u)).fetchone()
        if r:
            return r["story_id"], "url"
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
            return best[1], "simhash"
    # 本文がない・短い: 見出しの一致
    k = title_key(a["title"])
    if k:
        r = conn.execute("""SELECT id FROM stories WHERE title_key=? AND last_published_at >= ?
                            AND first_published_at <= ? LIMIT 1""", (k, lo, hi)).fetchone()
        if r:
            return r["id"], "title"
    return None, None


def _new_story(conn: sqlite3.Connection, a: sqlite3.Row) -> int:
    now = now_iso()
    w = _when(a)
    # 破棄して消した記事群の番号は使い回さない（元に戻すとき同じ番号で作り直すため）
    cur = conn.execute(
        """INSERT INTO stories (id, lead_article_id, title, first_published_at, last_published_at, simhash, title_key,
             created_at, updated_at) VALUES (1 + MAX(COALESCE((SELECT MAX(id) FROM stories), 0),
             COALESCE((SELECT MAX(discarded_story_id) FROM articles), 0)),?,?,?,?,?,?,?,?)""",
        (a["id"], a["title"], w, w, simhash(_article_text(conn, a)), title_key(a["title"]), now, now))
    return cur.lastrowid


def refresh_story(conn: sqlite3.Connection, story_id: int) -> None:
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
    pin, title = _story_title(conn, story_id, lead)
    conn.execute(
        """UPDATE stories SET lead_article_id=?, title_article_id=?, title=?, first_published_at=?, last_published_at=?, simhash=?,
             title_key=COALESCE(title_key, ?), n_articles=?, n_sources=?, updated_at=? WHERE id=?""",
        (lead["id"], pin, title, times[0], times[-1], h, title_key(lead["title"]), len(rows),
         len({r["source_id"] for r in rows}), now_iso(), story_id))


def _story_title(conn: sqlite3.Connection, story_id: int, lead: sqlite3.Row) -> tuple[int | None, str | None]:
    """記事群の見出しを (手で付けた見出しを使う記事の id, 見出し) で返す.

    代表記事の見出しを手で変えたら、あとで代表記事が入れ替わってもその見出しを使い続ける。
    """
    pin = conn.execute("""SELECT a.id, a.title_user FROM stories s JOIN articles a ON a.id=s.title_article_id
                          WHERE s.id=? AND a.story_id=s.id AND a.title_user IS NOT NULL""", (story_id,)).fetchone()
    if pin:
        return pin["id"], pin["title_user"]
    if lead["title_user"]:
        return lead["id"], lead["title_user"]
    return None, lead["title"]


def set_title(conn: sqlite3.Connection, article_id: int, title: str | None) -> str | None:
    """記事の見出しを手で変える。title が None か元の見出しと同じなら、元の見出しに戻す。付けた見出しを返す.

    元の見出し（articles.title）は残し、振り分け・記事群の判定・LLM にはそちらを使い続ける。
    """
    a = conn.execute("SELECT * FROM articles WHERE id=?", (article_id,)).fetchone()
    if not a:
        raise ValueError(f"記事 {article_id} がありません")
    if title is not None:
        title = " ".join(title.split())
        if not title:
            raise ValueError("見出しを入れてください")
        if len(title) > TITLE_MAX:
            raise ValueError(f"見出しは{TITLE_MAX}字までです（{len(title)}字）")
        if title == a["title"]:
            title = None
    conn.execute("UPDATE articles SET title_user=? WHERE id=?", (title, article_id))
    s = conn.execute("SELECT * FROM stories WHERE id=?", (a["story_id"],)).fetchone()
    if s:
        if title and s["lead_article_id"] == article_id:   # 代表記事を変えたら、それを記事群の見出しにする
            conn.execute("UPDATE stories SET title_article_id=? WHERE id=?", (article_id, s["id"]))
        lead = conn.execute("SELECT * FROM articles WHERE id=?", (s["lead_article_id"],)).fetchone()
        # updated_at は変えない（見出しを変えただけで振り分けをやり直さない）
        conn.execute("UPDATE stories SET title_article_id=?, title=? WHERE id=?",
                     (*_story_title(conn, s["id"], lead), s["id"]))
    conn.commit()
    return title


MARKS = {"star": "注目", "later": "後で読む"}


def set_mark(conn: sqlite3.Connection, story_id: int, mark: str, on: bool) -> None:
    """記事群に印（注目・後で読む）を付ける・外す。承認・却下とは関係なく残る."""
    if mark not in MARKS:
        raise ValueError(f"印の種類が違います: {mark}")
    if not conn.execute("SELECT 1 FROM stories WHERE id=?", (story_id,)).fetchone():
        raise ValueError(f"記事群 {story_id} がありません（ほかの記事群にまとめられた可能性があります）")
    if on:
        conn.execute("INSERT OR IGNORE INTO story_marks (story_id, mark, created_at) VALUES (?,?,?)",
                     (story_id, mark, now_iso()))
    else:
        conn.execute("DELETE FROM story_marks WHERE story_id=? AND mark=?", (story_id, mark))
    conn.commit()


def marks_of(conn: sqlite3.Connection, story_id: int) -> list[str]:
    have = {r["mark"] for r in conn.execute("SELECT mark FROM story_marks WHERE story_id=?", (story_id,))}
    return [m for m in MARKS if m in have]


def refresh_after_body(conn: sqlite3.Connection, story_id: int, article_id: int) -> None:
    """記事群に入ったあとで本文が届いた（見出しだけの購読記事の全文など）ときに、振り分けと LLM の抽出をやり直させる."""
    refresh_story(conn, story_id)
    conn.execute("UPDATE stories SET matched_at=NULL WHERE id=?", (story_id,))
    lead = conn.execute("SELECT lead_article_id FROM stories WHERE id=?", (story_id,)).fetchone()
    if lead and lead["lead_article_id"] == article_id:   # 要旨は代表記事から作るので、次の newsinfo llm で作り直す
        conn.execute("DELETE FROM llm_results WHERE story_id=? AND task='extract'", (story_id,))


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


# ---- 段階 4: 埋め込みによる判定（日英をまたぐ同じ記事群） ----

EMBED_SAME_LANG = 0.90     # 同じ言語どうしでまとめる類似度
EMBED_CROSS_LANG = 0.88    # 日英をまたぐとき（多言語埋め込みは言語が違うと類似度が下がりやすい）
EMBED_WINDOW_DAYS = 2


def _cos(a: list[float], b: list[float]) -> float:
    s = na = nb = 0.0
    for x, y in zip(a, b):
        s += x * y
        na += x * x
        nb += y * y
    return s / ((na ** 0.5) * (nb ** 0.5) or 1.0)


def _story_lang(conn, sid: int) -> str | None:
    r = conn.execute("""SELECT a.lang FROM stories s JOIN articles a ON a.id=s.lead_article_id WHERE s.id=?""",
                     (sid,)).fetchone()
    return (r["lang"] or "")[:2] or None if r else None


def _entities(conn, sid: int) -> set[str]:
    return {r["entity_id"] for r in conn.execute("SELECT entity_id FROM story_entities WHERE story_id=?", (sid,))}


def _has_split(conn, sid: int) -> bool:
    """人が分けた記事群は、埋め込みでまとめ直さない."""
    return conn.execute("SELECT 1 FROM articles WHERE story_id=? AND story_match='split' LIMIT 1",
                        (sid,)).fetchone() is not None


def merge_by_embedding(conn: sqlite3.Connection, story_ids: list[int] | None = None) -> int:
    """埋め込みが近く、注目対象（名寄せ後の固有名詞）が重なる記事群を1つにまとめる。まとめた数を返す.

    誤ってまとめる危険があるので、どちらにも注目対象が1つ以上あり、かつ重なることを条件にする。
    まとめた記事には story_match='embedding' を記録し、newsinfo group split で戻せる。
    """
    from .llm import unpack

    if story_ids is None:
        since = (datetime.now(timezone.utc) - timedelta(days=EMBED_WINDOW_DAYS * 2)).isoformat()
        story_ids = [r["id"] for r in conn.execute(
            "SELECT id FROM stories WHERE embedding IS NOT NULL AND last_published_at >= ?", (since,))]
    merged = 0
    gone: set[int] = set()
    for sid in story_ids:
        if sid in gone:
            continue
        s = conn.execute("SELECT * FROM stories WHERE id=?", (sid,)).fetchone()
        if not s or s["embedding"] is None:
            continue
        ents = _entities(conn, sid)
        if not ents or _has_split(conn, sid):
            continue
        v = unpack(s["embedding"])
        lang = _story_lang(conn, sid)
        when = datetime.fromisoformat(s["first_published_at"])
        lo = (when - timedelta(days=EMBED_WINDOW_DAYS)).isoformat()
        hi = (when + timedelta(days=EMBED_WINDOW_DAYS)).isoformat()
        for o in conn.execute("""SELECT id, embedding FROM stories WHERE id != ? AND embedding IS NOT NULL
                                 AND first_published_at BETWEEN ? AND ?""", (sid, lo, hi)).fetchall():
            if o["id"] in gone:
                continue
            oents = _entities(conn, o["id"])
            if not oents or not (ents & oents) or _has_split(conn, o["id"]):
                continue
            th = EMBED_SAME_LANG if _story_lang(conn, o["id"]) == lang else EMBED_CROSS_LANG
            if _cos(v, unpack(o["embedding"])) < th:
                continue
            keep, drop = sorted((sid, o["id"]))
            _merge(conn, keep, drop)
            gone.add(drop)
            merged += 1
            if drop == sid:
                break
    conn.commit()
    return merged


def _merge(conn: sqlite3.Connection, keep: int, drop: int) -> None:
    """記事群 drop を keep にまとめる。テーマ・事案への付け方は強い方（承認 > 自動 > 確認待ち、却下は残す）を残す."""
    conn.execute("UPDATE articles SET story_id=?, story_match='embedding' WHERE story_id=?", (keep, drop))
    rank = {"rejected": 4, "accepted": 3, "auto": 2, "pending": 1}
    for r in conn.execute("SELECT * FROM case_stories WHERE story_id=?", (drop,)).fetchall():
        k = conn.execute("SELECT * FROM case_stories WHERE case_id=? AND story_id=?", (r["case_id"], keep)).fetchone()
        if k is None:
            conn.execute("UPDATE case_stories SET story_id=? WHERE case_id=? AND story_id=?", (keep, r["case_id"], drop))
        else:
            if rank[r["state"]] > rank[k["state"]]:
                conn.execute("UPDATE case_stories SET state=?, score=MAX(score, ?) WHERE case_id=? AND story_id=?",
                             (r["state"], r["score"], r["case_id"], keep))
            conn.execute("DELETE FROM case_stories WHERE case_id=? AND story_id=?", (r["case_id"], drop))
    conn.execute("INSERT OR IGNORE INTO story_entities (story_id, entity_id) "
                 "SELECT ?, entity_id FROM story_entities WHERE story_id=?", (keep, drop))
    conn.execute("DELETE FROM story_entities WHERE story_id=?", (drop,))
    conn.execute("INSERT OR IGNORE INTO story_marks (story_id, mark, created_at) "
                 "SELECT ?, mark, created_at FROM story_marks WHERE story_id=?", (keep, drop))
    conn.execute("DELETE FROM story_marks WHERE story_id=?", (drop,))
    conn.execute("DELETE FROM llm_results WHERE story_id=?", (drop,))
    conn.execute("""UPDATE stories SET title_article_id=COALESCE(title_article_id,
                      (SELECT title_article_id FROM stories WHERE id=?)) WHERE id=?""", (drop, keep))
    conn.execute("DELETE FROM stories WHERE id=?", (drop,))
    refresh_story(conn, keep)
    conn.execute("UPDATE stories SET matched_at=NULL WHERE id=?", (keep,))   # 振り分けをやり直す


def split_article(conn: sqlite3.Connection, article_id: int) -> int:
    """記事を今の記事群から外し、その記事だけの新しい記事群にする（誤ってまとめたとき）。新しい記事群の id を返す."""
    a = conn.execute("SELECT * FROM articles WHERE id=?", (article_id,)).fetchone()
    if not a:
        raise ValueError(f"記事 {article_id} がありません")
    old = a["story_id"]
    n = conn.execute("SELECT COUNT(*) FROM articles WHERE story_id=?", (old,)).fetchone()[0] if old else 0
    if old and n <= 1:
        return old
    new = _new_story(conn, a)
    conn.execute("UPDATE articles SET story_id=?, story_match='split' WHERE id=?", (new, article_id))
    if old:
        refresh_story(conn, old)
    refresh_story(conn, new)
    conn.commit()
    return new
