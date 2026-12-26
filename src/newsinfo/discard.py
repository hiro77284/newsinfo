"""記事の破棄と、その取り消し.

破棄した記事は一覧・検索・日次まとめ・LLM の処理に出なくなる。articles の行（URL・本文の版）は残すので、
フィードに同じ記事がまた出ても新しい記事として戻ってこない（URL が登録済みのため）。

記事群のほうは、記事が1本も残らなければ行ごと消す（記事群を扱うすべての検索に条件を足さずに済むように）。
承認・却下、印、LLM の結果は JSON の控えにして記事の側に持ち、元に戻すときに同じ番号で作り直す。
"""
from __future__ import annotations

import json
import sqlite3

from .stories import refresh_story
from .themes import refresh_last_story
from .util import now_iso

_CHILDREN = ("case_stories", "llm_results", "story_marks", "story_entities")


def _begin(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def _story_changed(conn: sqlite3.Connection, story_id: int, old_lead: int | None) -> None:
    """記事が減った・戻った記事群を直し、振り分けをやり直させる."""
    refresh_story(conn, story_id)
    conn.execute("UPDATE stories SET matched_at=NULL WHERE id=?", (story_id,))
    lead = conn.execute("SELECT lead_article_id FROM stories WHERE id=?", (story_id,)).fetchone()[0]
    if old_lead is not None and lead != old_lead:    # 要旨は代表記事から作るので、次の newsinfo llm で作り直す
        conn.execute("DELETE FROM llm_results WHERE story_id=? AND task='extract'", (story_id,))


def _cases_of(conn: sqlite3.Connection, story_id: int) -> list[int]:
    return [r["case_id"] for r in conn.execute("SELECT case_id FROM case_stories WHERE story_id=?", (story_id,))]


def _take_snapshot(conn: sqlite3.Connection, story: sqlite3.Row) -> str:
    s = {k: story[k] for k in story.keys() if k != "embedding"}    # 埋め込みは次の newsinfo llm で作り直す
    return json.dumps({"stories": [s], **{t: [dict(r) for r in conn.execute(
        f"SELECT * FROM {t} WHERE story_id=?", (story["id"],))] for t in _CHILDREN}}, ensure_ascii=False)


def _insert(conn: sqlite3.Connection, table: str, row: dict) -> None:
    conn.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))


def _discard(conn: sqlite3.Connection, story_id: int, article_ids: list[int]) -> None:
    now = now_iso()
    story = conn.execute("SELECT * FROM stories WHERE id=?", (story_id,)).fetchone()
    cases = _cases_of(conn, story_id)
    marks = ",".join("?" * len(article_ids))
    left = conn.execute(f"SELECT COUNT(*) FROM articles WHERE story_id=? AND id NOT IN ({marks})",
                        (story_id, *article_ids)).fetchone()[0]
    conn.execute(f"UPDATE articles SET story_id=NULL, discarded_at=?, discarded_story_id=? WHERE id IN ({marks})",
                 (now, story_id, *article_ids))
    if left:
        _story_changed(conn, story_id, story["lead_article_id"])
    else:
        conn.execute("UPDATE articles SET discarded_story=? WHERE id=?", (_take_snapshot(conn, story), article_ids[0]))
        for t in _CHILDREN:
            conn.execute(f"DELETE FROM {t} WHERE story_id=?", (story_id,))
        conn.execute("DELETE FROM stories WHERE id=?", (story_id,))
    for c in cases:
        refresh_last_story(conn, c)


def discard_article(conn: sqlite3.Connection, article_id: int) -> bool:
    """記事を1本破棄する。既に破棄してあれば何もせず False."""
    _begin(conn)
    a = conn.execute("SELECT * FROM articles WHERE id=?", (article_id,)).fetchone()
    if not a:
        conn.rollback()
        raise ValueError(f"記事 {article_id} がありません")
    if not a["discarded_at"]:
        if a["story_id"]:
            _discard(conn, a["story_id"], [article_id])
        else:
            conn.execute("UPDATE articles SET discarded_at=? WHERE id=?", (now_iso(), article_id))
    conn.commit()
    return not a["discarded_at"]


def discard_story(conn: sqlite3.Connection, story_id: int) -> int:
    """記事群の記事をすべて破棄する。破棄した本数を返す."""
    _begin(conn)
    ids = [r["id"] for r in conn.execute("SELECT id FROM articles WHERE story_id=? ORDER BY id", (story_id,))]
    if not ids:
        conn.rollback()
        raise ValueError(f"記事群 {story_id} がありません（破棄したか、ほかの記事群にまとめられた可能性があります）")
    _discard(conn, story_id, ids)
    conn.commit()
    return len(ids)


def restore_articles(conn: sqlite3.Connection, article_ids: list[int]) -> int:
    """破棄した記事を戻す。戻した本数を返す（破棄していない記事は数えない）.

    元の記事群があればそこに、なければ控えから作り直して入れる。どちらもできない記事は記事群なしになるので、
    続けて assign_stories で入れる。
    """
    _begin(conn)
    n = 0
    touched: dict[int, int | None] = {}     # 記事を戻した記事群 → 戻す前の代表記事（控えから作り直したものは None）
    for aid in article_ids:
        a = conn.execute("SELECT * FROM articles WHERE id=? AND discarded_at IS NOT NULL", (aid,)).fetchone()
        if not a:
            continue
        sid = a["discarded_story_id"]
        s = conn.execute("SELECT lead_article_id FROM stories WHERE id=?", (sid,)).fetchone()
        if s:
            touched.setdefault(sid, s["lead_article_id"])
        elif sid is not None and _rebuild_story(conn, sid):
            touched[sid] = None
        else:
            sid = None
        conn.execute("""UPDATE articles SET story_id=?, discarded_at=NULL, discarded_story_id=NULL, discarded_story=NULL
                        WHERE id=?""", (sid, aid))
        n += 1
    for sid, lead in touched.items():
        _story_changed(conn, sid, lead)
        for c in _cases_of(conn, sid):
            refresh_last_story(conn, c)
    conn.commit()
    return n


def _rebuild_story(conn: sqlite3.Connection, story_id: int) -> bool:
    """控えから記事群を作り直す。控えは、最後に破棄した記事のどれか1本が持っている."""
    r = conn.execute("""SELECT id, discarded_story FROM articles WHERE discarded_story_id=? AND discarded_story IS NOT NULL
                        ORDER BY discarded_at DESC, id DESC LIMIT 1""", (story_id,)).fetchone()
    if not r:
        return False
    snap = json.loads(r["discarded_story"])
    _insert(conn, "stories", snap["stories"][0])
    for t in _CHILDREN:
        for row in snap[t]:
            # 破棄している間に消えた事案は飛ばす（番号は使い回されるので、作られた時刻も見る）
            if t == "case_stories" and not conn.execute("SELECT 1 FROM cases WHERE id=? AND created_at <= ?",
                                                        (row["case_id"], row["created_at"])).fetchone():
                continue
            _insert(conn, t, row)
    conn.execute("UPDATE articles SET discarded_story=NULL WHERE id=?", (r["id"],))
    return True


def restore_story(conn: sqlite3.Connection, story_id: int) -> int:
    """この記事群から最後に破棄したもの（まとめて破棄したなら全部）を戻す。戻した本数を返す."""
    ids = [r["id"] for r in conn.execute(
        """SELECT id FROM articles WHERE discarded_story_id=? AND discarded_at=
             (SELECT MAX(discarded_at) FROM articles WHERE discarded_story_id=?) ORDER BY id""", (story_id, story_id))]
    return restore_articles(conn, ids) if ids else 0


def restore_if_discarded(conn: sqlite3.Connection, article_id: int) -> None:
    """人がもう一度登録した記事は、破棄を取り消す（送ったのにどこにも出ない、とならないように）."""
    if conn.execute("SELECT 1 FROM articles WHERE id=? AND discarded_at IS NOT NULL", (article_id,)).fetchone():
        restore_articles(conn, [article_id])


def list_discarded(conn: sqlite3.Connection, limit: int = 300) -> list[sqlite3.Row]:
    """破棄した記事を新しい順に返す。together は、同じ記事群から同時に破棄した本数."""
    return conn.execute(
        """SELECT a.*, src.name AS src, (SELECT COUNT(*) FROM articles b WHERE b.discarded_story_id=a.discarded_story_id
                                           AND b.discarded_at=a.discarded_at) AS together
           FROM articles a LEFT JOIN sources src ON src.id=a.source_id
           WHERE a.discarded_at IS NOT NULL ORDER BY a.discarded_at DESC, a.discarded_story_id, a.id LIMIT ?""",
        (limit,)).fetchall()
