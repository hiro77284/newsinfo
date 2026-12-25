"""確認待ちの詳細表示: 分類の理由の読み解きと、本文の抜粋（当たった語の前後）."""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata

from .stories import story_text
from .themes import DEFAULT_AUTO, _nfkc, _pattern

CONTEXT = 90          # 当たった語の前後に出す文字数
MAX_EXCERPTS = 3
HEAD_CHARS = 300      # 当たった語が本文にないときに出す冒頭の長さ

Segment = tuple[str, bool]   # (文字列, 当たった語か)


def find_spans(text: str, words: list[str]) -> list[tuple[int, int]]:
    """text の中で words に当たる範囲（元の文字位置）。重なりはまとめる。照合の規則は振り分けと同じ."""
    norm = _nfkc(text)
    pos = None
    if len(norm) != len(text):    # ㌔→キロ のように長さが変わる文字があるときだけ、元の位置との対応を作る
        chars = [unicodedata.normalize("NFKC", c) for c in text]
        norm = "".join(chars)
        pos = [i for i, c in enumerate(chars) for _ in c]
    spans = []
    for w in words:
        for m in _pattern(w).finditer(norm):
            if m.end() > m.start():
                spans.append((pos[m.start()], pos[m.end() - 1] + 1) if pos else m.span())
    out: list[tuple[int, int]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(b, out[-1][1]))
        else:
            out.append((a, b))
    return out


def highlight(text: str, spans: list[tuple[int, int]], start: int = 0, end: int | None = None) -> list[Segment]:
    end = len(text) if end is None else end
    out, p = [], start
    for a, b in spans:
        a, b = max(a, start), min(b, end)
        if a >= b:
            continue
        if a > p:
            out.append((text[p:a], False))
        out.append((text[a:b], True))
        p = b
    if p < end:
        out.append((text[p:end], False))
    return out


def excerpts(body: str, words: list[str]) -> list[list[Segment]]:
    """本文から、words に当たる所の前後を最大 MAX_EXCERPTS か所抜き出す。当たらなければ冒頭."""
    text = re.sub(r"\s+", " ", body or "").strip()
    if not text:
        return []
    spans = find_spans(text, words)
    windows: list[list[int]] = []
    for a, b in spans:
        lo, hi = max(0, a - CONTEXT), min(len(text), b + CONTEXT)
        if windows and lo <= windows[-1][1]:
            # 近いものは1か所にまとめる（長くなりすぎたら、そこで打ち切る）
            if hi - windows[-1][0] <= CONTEXT * 5:
                windows[-1][1] = hi
                continue
            lo = windows[-1][1]
            if a < lo:    # もう出ている
                continue
        if len(windows) >= MAX_EXCERPTS:
            break
        windows.append([lo, hi])
    if not windows:
        windows = [[0, min(len(text), HEAD_CHARS)]]
    out = []
    for lo, hi in windows:
        segs = highlight(text, spans, lo, hi)
        out.append([("…", False)] * (lo > 0) + segs + [("…", False)] * (hi < len(text)))
    return out


class Describer:
    """確認待ちの1行（case_stories と cases.definition を含む）から、右側に出す内容を作る."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.entities = {r["id"]: (r["name"], json.loads(r["names"]))
                         for r in conn.execute("SELECT id, name, names FROM watch_entities")}

    def __call__(self, r: dict) -> dict:
        title, body = story_text(self.conn, r["id"])
        t, b = _nfkc(title), _nfkc(body)
        reasons, words = [], []
        for hit in [h for h in (r["reason"] or "").split(", ") if h]:
            kind, _, value = hit.partition(":")
            if kind in ("フィード", "分野") and value:
                reasons.append({"kind": kind, "text": value, "where": ""})
            elif hit in self.entities:
                name, names = self.entities[hit]
                reasons.append({"kind": "注目対象", "text": name, "where": ""})
                words += names
            else:
                p = _pattern(hit)
                n = len(p.findall(b))
                where = ["見出し"] * bool(p.search(t)) + [f"本文 {n} 回"] * bool(n)
                reasons.append({"kind": "キーワード", "text": hit, "where": "・".join(where)})
                words.append(hit)
        has_body = self.conn.execute("""SELECT 1 FROM article_versions v JOIN articles a ON a.id=v.article_id
                                        WHERE a.story_id=? LIMIT 1""", (r["id"],)).fetchone() is not None
        head = r["title"] or ""
        return {"reasons": reasons, "auto": float(json.loads(r["definition"]).get("auto", DEFAULT_AUTO)),
                "title": highlight(head, find_spans(head, words)), "excerpts": excerpts(body, words),
                "has_body": has_body}
