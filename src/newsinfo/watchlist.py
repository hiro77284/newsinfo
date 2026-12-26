"""注目対象台帳（watchlist.yaml）: 企業・人物・国・組織の日英の別名をまとめ、記事群の固有名詞を名寄せする.

構想書 7.5。LLM が抽出した固有名詞（人名・組織・地名）と見出しを、台帳の別名と照らして
注目対象の id（country:ua、org:eu など）に寄せ、story_entities に記録する。
テーマの定義に entities を書くと、その注目対象が出てくる記事群に点数が加わる（themes.py）。
"""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import yaml

TYPES = {"country", "org", "company", "person", "party", "place", "other"}


@dataclass
class Entity:
    id: str
    type: str
    name: str
    names: list[str] = field(default_factory=list)


def load_watchlist(path: Path) -> list[Entity]:
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    out, seen = [], set()
    for i, e in enumerate(raw.get("entities") or []):
        eid = str(e.get("id") or "").strip()
        if not eid:
            raise ValueError(f"entities[{i}] に id がありません")
        if eid in seen:
            raise ValueError(f"注目対象の id が重複しています: {eid}")
        seen.add(eid)
        typ = e.get("type") or eid.split(":", 1)[0]
        if typ not in TYPES:
            raise ValueError(f"{eid}: type が不正です: {typ}（{', '.join(sorted(TYPES))}）")
        names = [str(n) for n in (e.get("names") or [])]
        if not names:
            raise ValueError(f"{eid}: names が空です")
        out.append(Entity(id=eid, type=typ, name=e.get("name") or names[0], names=names))
    return out


def sync_watchlist(conn: sqlite3.Connection, ents: list[Entity]) -> None:
    conn.execute("DELETE FROM watch_entities")
    for e in ents:
        conn.execute("INSERT INTO watch_entities (id, type, name, names) VALUES (?,?,?,?)",
                     (e.id, e.type, e.name, json.dumps(e.names, ensure_ascii=False)))
    conn.commit()


def _norm(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "").lower().strip()


class Matcher:
    """別名 → 注目対象 id の照合。英数字の別名は単語境界、日本語は部分一致（2文字以上）."""

    def __init__(self, ents: list[tuple[str, list[str]]]):
        self.items: list[tuple[str, re.Pattern]] = []
        for eid, names in ents:
            for n in names:
                w = _norm(n)
                if not w:
                    continue
                if re.fullmatch(r"[a-z0-9][a-z0-9 .\-'&]*", w):
                    self.items.append((eid, re.compile(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])")))
                elif len(w) >= 2:
                    self.items.append((eid, re.compile(re.escape(w))))

    @classmethod
    def from_db(cls, conn: sqlite3.Connection) -> "Matcher":
        return cls([(r["id"], json.loads(r["names"])) for r in conn.execute("SELECT id, names FROM watch_entities")])

    def match(self, texts: list[str]) -> set[str]:
        out = set()
        for t in texts:
            nt = _norm(t)
            for eid, p in self.items:
                if eid not in out and p.search(nt):
                    out.add(eid)
        return out


def tag_story(conn: sqlite3.Connection, story_id: int, extract: dict | None, title: str | None,
              matcher: Matcher | None = None) -> set[str]:
    """記事群の注目対象を記録する。LLM の抽出結果がなければ見出しだけで照合する."""
    matcher = matcher or Matcher.from_db(conn)
    texts = [title or ""]
    if extract:
        for k in ("people", "organizations", "places"):
            texts += [str(x) for x in extract.get(k) or []]
    found = matcher.match(texts)
    conn.execute("DELETE FROM story_entities WHERE story_id=?", (story_id,))
    if not conn.execute("SELECT 1 FROM stories WHERE id=?", (story_id,)).fetchone():   # 処理の途中で破棄された
        return set()
    for eid in found:
        conn.execute("INSERT OR IGNORE INTO story_entities (story_id, entity_id) VALUES (?,?)", (story_id, eid))
    return found


def unknown_names(conn: sqlite3.Connection, days: int = 7, min_count: int = 3) -> list[tuple[str, str, int]]:
    """台帳にない固有名詞のうち、直近 days 日に min_count 回以上出たもの（追加候補）。(種類, 名前, 回数)."""
    from collections import Counter
    from datetime import datetime, timedelta, timezone

    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    m = Matcher.from_db(conn)
    cnt: Counter = Counter()
    for r in conn.execute("""SELECT r.result FROM llm_results r JOIN stories s ON s.id=r.story_id
                             WHERE r.task='extract' AND r.result IS NOT NULL AND s.first_published_at >= ?""",
                          (since,)):
        res = json.loads(r["result"])
        for k in ("people", "organizations", "places"):
            for n in set(res.get(k) or []):
                if n and not m.match([n]):
                    cnt[(k, n)] += 1
    return [(k, n, c) for (k, n), c in cnt.most_common() if c >= min_count]
