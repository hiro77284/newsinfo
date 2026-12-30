"""テーマ・事案の定義と、記事群の振り分け（キーワード）.

構想書 3.1・7章。Step 2 はキーワードだけで振り分ける（固有名詞・埋め込みは Step 3）。

スコアの付け方（記事群ごと・テーマごと）:
  - 見出しにキーワードが出たら 1語あたり TITLE_WEIGHT 点
  - 本文に出たら 1回あたり 1 点（1語あたり BODY_CAP 点まで）
  - exclude のキーワードが見出しにあれば対象外、本文にあれば減点
  - entities（注目対象台帳の id）が記事群に出てくれば 1つあたり ENTITY_WEIGHT 点（ENTITY_CAP 点まで。Step 3）
  合計が auto 以上なら自動で付け、review 以上なら確認待ちにする。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from .stories import story_text
from .util import now_iso

TITLE_WEIGHT = 3.0
BODY_CAP = 3.0
EXCLUDE_PENALTY = 3.0
ENTITY_WEIGHT = 2.0
ENTITY_CAP = 4.0
DEFAULT_AUTO = 5.0
DEFAULT_REVIEW = 2.0
KINDS = {"event", "reading"}


@dataclass
class ThemeDef:
    key: str
    name: str
    kind: str = "event"
    keywords: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)   # 指定した情報源の記事群だけを対象にする
    entities: list[str] = field(default_factory=list)  # 注目対象台帳の id
    feeds: list[str] = field(default_factory=list)     # "情報源id:ラベル" か URL。このフィードの記事は自動で付ける
    categories: list[str] = field(default_factory=list)  # LLM の分野判定（llm.CATEGORIES）。当たれば自動で付ける
    auto: float = DEFAULT_AUTO
    review: float = DEFAULT_REVIEW
    enabled: bool = True

    def definition(self) -> dict:
        return {"keywords": self.keywords, "exclude": self.exclude, "sources": self.sources,
                "entities": self.entities, "feeds": self.feeds, "categories": self.categories,
                "auto": self.auto, "review": self.review}


def load_themes(path: Path) -> list[ThemeDef]:
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    out, seen = [], set()
    for i, t in enumerate(raw.get("themes") or []):
        key = str(t.get("id") or "").strip()
        if not key:
            raise ValueError(f"themes[{i}] に id がありません")
        if key in seen:
            raise ValueError(f"テーマ id が重複しています: {key}")
        seen.add(key)
        kind = t.get("kind", "event")
        if kind not in KINDS:
            raise ValueError(f"{key}: kind は event / reading のどちらかです")
        kw = t.get("keywords") or {}
        if isinstance(kw, list):
            kw = {"any": kw}
        words = [str(w) for w in (kw.get("any") or [])]
        feeds = [str(f) for f in (t.get("feeds") or [])]
        cats = [str(c) for c in (t.get("categories") or [])]
        ents = [str(e) for e in (t.get("entities") or [])]
        if not (words or feeds or cats or ents):
            raise ValueError(f"{key}: keywords.any・feeds・categories・entities のどれかが必要です")
        from .llm import CATEGORIES
        bad = [c for c in cats if c not in CATEGORIES]
        if bad:
            raise ValueError(f"{key}: categories に使えない分野があります: {', '.join(bad)}"
                             f"（使える分野: {'、'.join(CATEGORIES)}）")
        th = t.get("threshold") or {}
        out.append(ThemeDef(
            key=key, name=t.get("name") or key, kind=kind, keywords=words,
            exclude=[str(w) for w in (kw.get("exclude") or [])], sources=list(t.get("sources") or []),
            entities=ents, feeds=feeds, categories=cats,
            auto=float(th.get("auto", DEFAULT_AUTO)), review=float(th.get("review", DEFAULT_REVIEW)),
            enabled=bool(t.get("enabled", True))))
    return out


def _fingerprint(defn: dict) -> str:
    return hashlib.sha256(json.dumps(defn, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def sync_themes(conn: sqlite3.Connection, defs: list[ThemeDef]) -> list[int]:
    """テーマ台帳を DB に反映する。定義が変わったテーマの id を返す（振り分けのやり直し用）."""
    now = now_iso()
    changed = []
    keys = set()
    for d in defs:
        keys.add(d.key)
        defn = d.definition()
        fp = _fingerprint(defn)
        r = conn.execute("SELECT id, fingerprint FROM cases WHERE theme_key=?", (d.key,)).fetchone()
        if r is None:
            cur = conn.execute(
                """INSERT INTO cases (level, theme_key, name, kind, definition, fingerprint, enabled, created_at,
                     updated_at) VALUES ('theme',?,?,?,?,?,?,?,?)""",
                (d.key, d.name, d.kind, json.dumps(defn, ensure_ascii=False), fp, int(d.enabled), now, now))
            changed.append(cur.lastrowid)
        else:
            conn.execute("""UPDATE cases SET name=?, kind=?, definition=?, fingerprint=?, enabled=?, updated_at=?
                            WHERE id=?""",
                         (d.name, d.kind, json.dumps(defn, ensure_ascii=False), fp, int(d.enabled), now, r["id"]))
            if r["fingerprint"] != fp:
                changed.append(r["id"])
    for r in conn.execute("SELECT id, theme_key FROM cases WHERE level='theme'").fetchall():
        if r["theme_key"] not in keys:
            conn.execute("UPDATE cases SET enabled=0 WHERE id=?", (r["id"],))
    conn.commit()
    return changed


# ---- キーワードの照合 ----

def _nfkc(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "")


def _norm(s: str) -> str:
    return _nfkc(s).lower()


def _pattern(word: str) -> re.Pattern:
    """英数字だけの語は単語境界で照合する（EU が EURO に当たらないように）。日本語は部分一致.

    大文字だけで書いた語（IT、AI、EU など）は大文字のときだけ当てる（代名詞の it などに当たらないように）。
    ほかは大文字・小文字を区別しない。照合する文は _nfkc だけを通したもの。
    """
    raw = _nfkc(word)
    if raw.isupper() and re.fullmatch(r"[A-Z0-9][A-Z0-9 .\-']*", raw):
        return re.compile(r"(?<![A-Za-z0-9])" + re.escape(raw) + r"(?![A-Za-z0-9])")
    w = raw.lower()
    if re.fullmatch(r"[a-z0-9][a-z0-9 .\-']*", w):
        return re.compile(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", re.IGNORECASE)
    return re.compile(re.escape(w), re.IGNORECASE)


@dataclass
class Score:
    score: float
    hits: list[str]


def score_text(defn: dict, title: str, body: str, entities: set[str] | None = None,
               feeds: set[str] | None = None, categories: set[str] | None = None) -> Score:
    """feeds は記事群の記事が来たフィード（"情報源id:ラベル" と URL の両方）、categories は LLM の分野判定."""
    t, b = _nfkc(title), _nfkc(body)
    total = 0.0
    hits = []
    # フィード・分野が当たれば、それだけで自動の点数に届く（除外語は下で効く）
    whole = [f"フィード:{f}" for f in defn.get("feeds") or [] if feeds and f in feeds]
    whole += [f"分野:{c}" for c in defn.get("categories") or [] if categories and c in categories]
    if whole:
        total += float(defn.get("auto", DEFAULT_AUTO))
        hits += whole
    ent_hits = [e for e in defn.get("entities") or [] if entities and e in entities]
    if ent_hits:
        total += min(ENTITY_WEIGHT * len(ent_hits), ENTITY_CAP)
        hits += ent_hits
    for w in defn.get("keywords") or []:
        p = _pattern(w)
        s = 0.0
        if p.search(t):
            s += TITLE_WEIGHT
        n = len(p.findall(b))
        s += min(float(n), BODY_CAP)
        if s:
            hits.append(w)
            total += s
    for w in defn.get("exclude") or []:
        p = _pattern(w)
        if p.search(t):
            return Score(0.0, [])
        if p.search(b):
            total -= EXCLUDE_PENALTY
    return Score(max(total, 0.0), hits)


# ---- 振り分け ----

@dataclass
class AssignStats:
    auto: int = 0
    pending: int = 0


def _active_cases(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("""SELECT * FROM cases WHERE enabled=1 AND state != 'closed'
                           ORDER BY level DESC, id""").fetchall()   # theme が先、case が後


def assign_cases(conn: sqlite3.Connection, story_ids: list[int] | None = None,
                 case_ids: list[int] | None = None, days: int | None = None) -> AssignStats:
    """記事群をテーマ・事案に振り分ける.

    story_ids を省略すると「まだどのテーマ・事案とも照合していない記事群」を対象にする。
    case_ids を指定すると、そのテーマ・事案についてだけ照合し直す（定義を変えたとき）。人が決めた
    承認・却下はやり直しても変えない。
    """
    st = AssignStats()
    cases = [c for c in _active_cases(conn) if not case_ids or c["id"] in case_ids]
    if not cases:
        return st
    if story_ids is None:
        if case_ids:
            since = (datetime.now(timezone.utc) - timedelta(days=days or 30)).isoformat()
            story_ids = [r["id"] for r in conn.execute("SELECT id FROM stories WHERE last_published_at >= ?", (since,))]
        else:
            story_ids = [r["id"] for r in conn.execute(
                "SELECT id FROM stories WHERE matched_at IS NULL OR matched_at < updated_at")]
    now = now_iso()
    for sid in story_ids:
        st_row = conn.execute("SELECT last_published_at FROM stories WHERE id=?", (sid,)).fetchone()
        if st_row is None:   # 埋め込みでほかの記事群にまとめられて消えた
            continue
        title, body = story_text(conn, sid)
        srcs = {r["source_id"] for r in conn.execute("SELECT DISTINCT source_id FROM articles WHERE story_id=?", (sid,))}
        ents = {r["entity_id"] for r in conn.execute("SELECT entity_id FROM story_entities WHERE story_id=?", (sid,))}
        feeds: set[str] = set()
        for r in conn.execute("""SELECT f.url, f.source_id, f.label FROM feeds f
                                 WHERE f.url IN (SELECT feed_url FROM articles WHERE story_id=?)""", (sid,)):
            feeds.add(r["url"])
            if r["label"]:
                feeds.add(f"{r['source_id']}:{r['label']}")
        from .llm import story_categories
        cats = story_categories(conn, sid)
        for c in cases:
            defn = json.loads(c["definition"])
            if defn.get("sources") and not (srcs & set(defn["sources"])):
                continue
            if c["parent_id"]:
                # 事案は、親テーマに付いている（自動・承認）記事群だけを対象にする
                p = conn.execute("""SELECT 1 FROM case_stories WHERE case_id=? AND story_id=?
                                    AND state IN ('auto','accepted')""", (c["parent_id"], sid)).fetchone()
                if not p:
                    continue
            sc = score_text(defn, title, body, ents, feeds, cats)
            prev = conn.execute("SELECT state FROM case_stories WHERE case_id=? AND story_id=?",
                                (c["id"], sid)).fetchone()
            if prev and prev["state"] in ("accepted", "rejected"):
                continue
            auto, review = float(defn.get("auto", DEFAULT_AUTO)), float(defn.get("review", DEFAULT_REVIEW))
            state = "auto" if sc.score >= auto else "pending" if sc.score >= review else None
            if state is None:
                if prev:
                    conn.execute("DELETE FROM case_stories WHERE case_id=? AND story_id=?", (c["id"], sid))
                continue
            conn.execute(
                """INSERT INTO case_stories (case_id, story_id, score, reason, state, created_at) VALUES (?,?,?,?,?,?)
                   ON CONFLICT(case_id, story_id) DO UPDATE SET score=excluded.score, reason=excluded.reason,
                     state=excluded.state""",
                (c["id"], sid, sc.score, ", ".join(sc.hits), state, now))
            if not prev or prev["state"] != state:
                if state == "auto":
                    st.auto += 1
                else:
                    st.pending += 1
            if state == "auto":
                conn.execute("UPDATE cases SET last_story_at=MAX(COALESCE(last_story_at,''), ?) WHERE id=?",
                             (st_row["last_published_at"], c["id"]))
        conn.execute("UPDATE stories SET matched_at=? WHERE id=?", (now, sid))
    conn.commit()
    return st


def decide(conn: sqlite3.Connection, case_id: int, story_id: int, accept: bool) -> None:
    """確認待ちを承認・却下する（自動で付いたものを外すのにも使う）."""
    now = now_iso()
    cur = conn.execute("""UPDATE case_stories SET state=?, decided_at=? WHERE case_id=? AND story_id=?""",
                       ("accepted" if accept else "rejected", now, case_id, story_id))
    if cur.rowcount == 0:
        conn.execute("""INSERT INTO case_stories (case_id, story_id, score, reason, state, created_at, decided_at)
                        VALUES (?,?,0,'手動',?,?,?)""", (case_id, story_id, "accepted" if accept else "rejected", now, now))
    if accept:
        st = conn.execute("SELECT last_published_at FROM stories WHERE id=?", (story_id,)).fetchone()
        if st:
            conn.execute("UPDATE cases SET last_story_at=MAX(COALESCE(last_story_at,''), ?) WHERE id=?",
                         (st["last_published_at"], case_id))
    conn.commit()


@dataclass
class BulkDecision:
    """一括で付けた・外した結果。before は取り消し用（変えた記事群 → 変える前の (state, decided_at)、なければ None）."""
    case_id: int
    state: str
    at: str
    before: dict[int, tuple[str, str | None] | None] = field(default_factory=dict)
    same: int = 0       # もともと付いていた（外すときは、付いていなかった）
    missing: int = 0    # 破棄・統合されて、もうない記事群


def decide_many(conn: sqlite3.Connection, case_id: int, story_ids: list[int], accept: bool) -> BulkDecision:
    """複数の記事群を、1つのテーマ・事案にまとめて付ける・外す（全部できるか、何も変わらないか）.

    自動で付いているものを付けると「承認」になり、以後の振り分けで外れなくなる。
    付いていない記事群は、外しても何も記録しない（あとでキーワードに当たれば付く）。
    """
    b = BulkDecision(case_id, "accepted" if accept else "rejected", now_iso())
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    with conn:
        for sid in dict.fromkeys(story_ids):
            if not conn.execute("SELECT 1 FROM stories WHERE id=?", (sid,)).fetchone():
                b.missing += 1
                continue
            r = conn.execute("SELECT state, decided_at FROM case_stories WHERE case_id=? AND story_id=?",
                             (case_id, sid)).fetchone()
            if (r and r["state"] == b.state) or (not r and not accept):
                b.same += 1
                continue
            b.before[sid] = (r["state"], r["decided_at"]) if r else None
            conn.execute(
                """INSERT INTO case_stories (case_id, story_id, score, reason, state, created_at, decided_at)
                   VALUES (?,?,0,'手動',?,?,?)
                   ON CONFLICT(case_id, story_id) DO UPDATE SET state=excluded.state, decided_at=excluded.decided_at""",
                (case_id, sid, b.state, b.at, b.at))
        refresh_last_story(conn, case_id)
    return b


def undo_many(conn: sqlite3.Connection, b: BulkDecision) -> int:
    """decide_many の前の状態に戻し、戻した数を返す。そのあと別の操作で変わったものは、そのままにする."""
    n = 0
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    with conn:
        for sid, old in b.before.items():
            key = (b.case_id, sid, b.state, b.at)
            where = "WHERE case_id=? AND story_id=? AND state=? AND decided_at=?"
            if old:
                cur = conn.execute(f"UPDATE case_stories SET state=?, decided_at=? {where}", (*old, *key))
            else:
                cur = conn.execute(f"DELETE FROM case_stories {where}", key)
            n += cur.rowcount
        refresh_last_story(conn, b.case_id)
    return n


def undo_decision(conn: sqlite3.Connection, case_id: int, story_id: int) -> bool:
    """直前の承認・却下を取り消して確認待ちに戻す。戻すものがなければ False."""
    cur = conn.execute("""UPDATE case_stories SET state='pending', decided_at=NULL
                          WHERE case_id=? AND story_id=? AND state IN ('accepted','rejected')""", (case_id, story_id))
    if cur.rowcount:
        refresh_last_story(conn, case_id)
    conn.commit()
    return bool(cur.rowcount)


def refresh_last_story(conn: sqlite3.Connection, case_id: int) -> None:
    conn.execute("""UPDATE cases SET last_story_at=(SELECT MAX(s.last_published_at) FROM case_stories cs
                      JOIN stories s ON s.id=cs.story_id WHERE cs.case_id=cases.id
                      AND cs.state IN ('auto','accepted')) WHERE id=?""", (case_id,))


class DuplicateCase(ValueError):
    """同じテーマに同じ名前の事案（終了したものを除く）が既にある."""

    def __init__(self, name: str, case_id: int, same: bool):
        super().__init__(f"事案「{name}」は既にあります（番号 {case_id}）。キーワードはその事案のページで変えられます")
        self.case_id = case_id
        self.same = same    # キーワードと除外する語も同じ（ボタンの二度押しなど）


def _same_name(conn: sqlite3.Connection, name: str, parent_id: int | None) -> sqlite3.Row | None:
    """同じテーマにある、同じ名前の（終了していない）事案."""
    rows = conn.execute("""SELECT id, name, definition FROM cases WHERE level='case' AND parent_id IS ?
                           AND state != 'closed' ORDER BY id""", (parent_id,)).fetchall()
    return next((r for r in rows if _norm(r["name"]) == _norm(name)), None)


def create_case(conn: sqlite3.Connection, name: str, keywords: list[str], exclude: list[str] | None = None,
                parent_id: int | None = None, auto: float = DEFAULT_AUTO, review: float = DEFAULT_REVIEW) -> int:
    """事案を作る（キーワードで振り分け）。parent_id はテーマの id。同じテーマに同名の事案があれば DuplicateCase."""
    if not keywords:
        raise ValueError("キーワードを1つ以上指定してください")
    if parent_id is not None:
        p = conn.execute("SELECT level FROM cases WHERE id=?", (parent_id,)).fetchone()
        if not p:
            raise ValueError(f"テーマ {parent_id} がありません")
    defn = {"keywords": keywords, "exclude": exclude or [], "sources": [], "auto": auto, "review": review}
    now = now_iso()
    # 確認と登録の間に、二度押しの2つ目の要求が割り込まないようにする
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    r = _same_name(conn, name, parent_id)
    if r:
        conn.rollback()
        old = json.loads(r["definition"])
        raise DuplicateCase(r["name"], r["id"], all((old.get(k) or []) == defn[k] for k in ("keywords", "exclude")))
    cur = conn.execute(
        """INSERT INTO cases (level, name, kind, parent_id, definition, fingerprint, created_at, updated_at)
           VALUES ('case',?,'event',?,?,?,?,?)""",
        (name, parent_id, json.dumps(defn, ensure_ascii=False), _fingerprint(defn), now, now))
    conn.commit()
    return cur.lastrowid


def update_case(conn: sqlite3.Connection, case_id: int, keywords: list[str], exclude: list[str] | None = None,
                days: int = 30) -> AssignStats:
    """事案のキーワードを変え、直近 days 日の記事群と、いま付いている記事群を振り分け直す.

    付いている記事群は古いものも見直す（外したキーワードだけで付いていたものが残らないように）。
    人が承認・却下したものは変えない。
    """
    c = conn.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
    if not c or c["level"] != "case":
        raise ValueError("キーワードを変えられるのは事案だけです（テーマは themes.yaml で変えます）")
    if c["state"] == "closed":
        raise ValueError("終了した事案のキーワードは変えられません")
    if not keywords:
        raise ValueError("キーワードを1つ以上指定してください")
    defn = json.loads(c["definition"])
    defn.update(keywords=keywords, exclude=exclude or [])
    conn.execute("UPDATE cases SET definition=?, fingerprint=?, updated_at=? WHERE id=?",
                 (json.dumps(defn, ensure_ascii=False), _fingerprint(defn), now_iso(), case_id))
    conn.commit()
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    ids = [r["id"] for r in conn.execute(
        """SELECT id FROM stories WHERE last_published_at >= ?
           UNION SELECT story_id FROM case_stories WHERE case_id=? AND state IN ('auto','pending')""",
        (since, case_id))]
    st = assign_cases(conn, story_ids=ids, case_ids=[case_id])
    refresh_last_story(conn, case_id)
    conn.commit()
    return st


def close_case(conn: sqlite3.Connection, case_id: int) -> None:
    """事案を終える（振り分けの対象から外す）。付いている記事群は残す."""
    conn.execute("UPDATE cases SET state='closed', updated_at=? WHERE id=? AND level='case' AND state != 'closed'",
                 (now_iso(), case_id))
    conn.commit()


def reopen_case(conn: sqlite3.Connection, case_id: int) -> tuple[AssignStats, int]:
    """終えた事案を再開し、終えていた間の記事群も振り分ける（最低でも直近30日）。(結果, さかのぼった日数) を返す."""
    c = conn.execute("SELECT * FROM cases WHERE id=? AND level='case'", (case_id,)).fetchone()
    if not c or c["state"] != "closed":
        raise ValueError("再開できるのは、終了した事案だけです")
    r = _same_name(conn, c["name"], c["parent_id"])
    if r:
        raise ValueError(f"同じ名前の事案「{r['name']}」（番号 {r['id']}）があるため再開できません。先にそちらを終えてください")
    away = datetime.now(timezone.utc) - datetime.fromisoformat(c["updated_at"])
    days = max(30, away.days + 1)
    conn.execute("UPDATE cases SET state='active', updated_at=? WHERE id=?", (now_iso(), case_id))
    conn.commit()
    return assign_cases(conn, case_ids=[case_id], days=days), days


def delete_case(conn: sqlite3.Connection, case_id: int, created_at: str) -> None:
    """事案と、記事群との結び付き（承認・却下の記録を含む）を消す。記事・記事群は残る。元に戻せない.

    created_at は確認画面に出した事案のもの。番号は削除後に使い回されるので、古い画面から別の事案を消さないよう照合する。
    """
    c = conn.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
    if not c or c["level"] != "case":
        raise ValueError("削除できるのは事案だけです（テーマは themes.yaml で変えます）")
    if c["created_at"] != created_at:
        raise ValueError("画面が古くなっています。内容を確かめて、もう一度削除してください")
    if conn.execute("SELECT 1 FROM cases WHERE parent_id=?", (case_id,)).fetchone():
        raise ValueError("配下に事案があるため削除できません")
    conn.execute("DELETE FROM case_stories WHERE case_id=?", (case_id,))
    conn.execute("DELETE FROM cases WHERE id=?", (case_id,))
    conn.commit()


def resolve_case(conn: sqlite3.Connection, ref: str) -> sqlite3.Row | None:
    """数字なら id、それ以外はテーマの id（themes.yaml）で探す."""
    if ref.isdigit():
        return conn.execute("SELECT * FROM cases WHERE id=?", (int(ref),)).fetchone()
    return conn.execute("SELECT * FROM cases WHERE theme_key=?", (ref,)).fetchone()
