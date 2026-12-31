"""記事の検索条件: 語・記事番号・情報源・URL（Web 画面の /search）.

結果はそのまま一括で分類できるので、違う種類の当たり方を黙って混ぜない。数字や情報源の id に見える語でも、
既定では語として探し、番号・情報源として探し直すリンク（hints）を別に出す。URL だけは紛れないので自動で切り替える。
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field

from .urls import canon_url

KINDS = {"": "見出し・説明文", "title": "見出しだけ", "id": "記事番号", "source": "情報源（id・名前）", "url": "URL"}
MAX_IDS = 500          # 一度に探せる記事番号の数
MAX_INT = 2**63 - 1    # SQLite の整数の上限


@dataclass
class Query:
    by: str                                   # KINDS のどれで探したか
    where: str = "0"                          # articles a の条件
    params: list = field(default_factory=list)
    all_time: bool = False                    # 期間で絞らない（番号・URL で記事を名指ししたとき）
    note: str = ""                            # 何で探したかの説明


def _like(s: str) -> str:
    """部分一致のパターン（% と _ は文字として探す。ESCAPE '\\' と組で使う）."""
    return "%" + re.sub(r"([\\%_])", r"\\\1", s) + "%"


def _any(cols: tuple[str, ...], text: str) -> tuple[str, list]:
    return "(" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in cols) + ")", [_like(text)] * len(cols)


def parse_ids(q: str) -> list[int]:
    """「123, 記事 124」→ [123, 124]。番号以外が混じっていたら空."""
    parts = re.split(r"[\s,、，]+", re.sub(r"記事\s*", " ", q).strip())
    if not all(re.fullmatch(r"\d{1,19}", p) for p in parts):
        return []
    return [n for n in dict.fromkeys(int(p) for p in parts) if n <= MAX_INT][:MAX_IDS]


def find_sources(conn: sqlite3.Connection, q: str) -> list[sqlite3.Row]:
    """id が一致する情報源。なければ id か名前に含まれるもの."""
    exact = conn.execute("SELECT id, name FROM sources WHERE id=? COLLATE NOCASE", (q,)).fetchall()
    if exact:
        return exact
    cond, params = _any(("id", "name"), q)
    return conn.execute(f"SELECT id, name FROM sources WHERE {cond} ORDER BY id", params).fetchall()


def _url_query(conn: sqlite3.Connection, q: str) -> Query:
    """記事の URL と一致すればその記事だけ。なければ URL の一部として探す."""
    try:
        rest = canon_url(q if re.match(r"https?://", q, re.I) else "https://" + q).split("://", 1)[1]
    except ValueError:                        # http://[ など
        return Query("url", note="URL の形になっていません")
    urls = [f"https://{rest}", f"http://{rest}"]
    if conn.execute("SELECT 1 FROM articles WHERE url IN (?,?) OR canonical_url IN (?,?)", urls * 2).fetchone():
        return Query("url", "(a.url IN (?,?) OR a.canonical_url IN (?,?))", urls * 2, True, "URL が一致した記事（期間を問わない）")
    # 「expert/articles」のような途中だけの指定は、ホスト名とみなした正規化（小文字化など）をしないで探す
    host = rest.split("/", 1)[0]
    part = rest.rstrip("/") if "." in host else q.strip("/")
    cond, params = _any(("a.url", "a.canonical_url"), part)
    return Query("url", cond, params, note=f"URL に「{part}」を含む記事")


def build(conn: sqlite3.Connection, q: str, by: str = "") -> Query:
    q = q.strip()
    if by not in KINDS:
        by = ""
    if re.match(r"https?://\S+$", q, re.I):
        by = "url"
    if by == "url":
        return _url_query(conn, q)
    if by == "id":
        ids = parse_ids(q)
        if not ids:
            return Query("id", note="記事番号を数字で入れてください（空白か , で区切って複数も可）")
        return Query("id", f"a.id IN ({','.join('?' * len(ids))})", ids, True, "番号が一致した記事（期間を問わない）")
    if by == "source":
        src = find_sources(conn, q)
        if not src:
            return Query("source", note="当てはまる情報源がありません。id は「取得状況」で見られます")
        names = "、".join(f"{s['name']}（{s['id']}）" for s in src[:10]) + (f" ほか {len(src) - 10}" if len(src) > 10 else "")
        # 名前の一部で多数に当たることがあるので、SQL の変数の数に縛られない形で渡す
        cond, params = ("id=?", [src[0]["id"]]) if len(src) == 1 else _any(("id", "name"), q)
        return Query("source", f"a.source_id IN (SELECT id FROM sources WHERE {cond})", params, note=f"情報源: {names}")
    cols = ("a.title", "a.title_user") + (() if by == "title" else ("a.summary",))
    cond, params = _any(cols, q)
    return Query(by, cond, params)


def hints(conn: sqlite3.Connection, q: str) -> dict:
    """語として探したとき、同じ文字が記事・記事群の番号や情報源の id でもあれば、それを返す."""
    q = q.strip()
    out: dict = {"article": None, "story": None, "source": None}
    ids = parse_ids(q)
    if len(ids) == 1:
        if conn.execute("SELECT 1 FROM articles WHERE id=?", ids).fetchone():
            out["article"] = ids[0]
        if conn.execute("SELECT 1 FROM stories WHERE id=?", ids).fetchone():
            out["story"] = ids[0]
    out["source"] = conn.execute("SELECT id, name FROM sources WHERE id=? COLLATE NOCASE", (q,)).fetchone()
    return out
