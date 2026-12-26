"""確認待ちの詳細表示: 分類の理由の読み解きと、本文の抜粋（当たった語の前後）."""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata

from .store import latest_version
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


def fetch_error_ja(err: str) -> str:
    """本文を取れなかった理由（articles.fetch_error）を、画面に出す文にする."""
    if err in ("HTTP 404", "HTTP 410"):
        return f"記事のページがありません（{err}）"
    if err in ("HTTP 401", "HTTP 402", "HTTP 403", "HTTP 429", "HTTP 451"):
        return f"サイトがサーバからの取得を断りました（{err}）"
    if err.startswith("HTTP "):
        return f"サイトがエラーを返しました（{err}）"
    if err == "本文が見つからない" or err.startswith("抽出失敗"):
        return "ページは開けましたが、本文を取り出せませんでした"
    return f"サイトに接続できませんでした（{err}）"


class Describer:
    """確認待ちの1行（case_stories と cases.definition を含む）から、右側に出す内容を作る.

    full=True なら、保存した本文の全文も付ける。
    """

    def __init__(self, conn: sqlite3.Connection, full: bool = False):
        self.conn = conn
        self.full = full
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
        # 本文のある記事のうち、story_text が使うもの（代表記事を優先）
        src = self.conn.execute("""SELECT a.id, a.status FROM articles a WHERE a.story_id=?
                                     AND EXISTS (SELECT 1 FROM article_versions v WHERE v.article_id=a.id)
                                   ORDER BY (a.id = ?) DESC, COALESCE(a.published_at, a.first_seen_at) LIMIT 1""",
                                (r["id"], r["lead_article_id"])).fetchone()
        lead = self.conn.execute("""SELECT a.id, a.url, a.kind, a.fetch_error, COALESCE(s.fetch_manual, 1) AS fetch_manual
                                    FROM articles a LEFT JOIN sources s ON s.id=a.source_id WHERE a.id=?""",
                                 (r["lead_article_id"],)).fetchone()
        text = latest_version(self.conn, src["id"])["body"] if src and self.full else ""
        head = r["title"] or ""
        return {"reasons": reasons, "auto": float(json.loads(r["definition"]).get("auto", DEFAULT_AUTO)),
                "title": highlight(head, find_spans(head, words)), "excerpts": excerpts(body, words),
                "body_id": src["id"] if src else None, "partial": bool(src) and src["status"] == "partial",
                "body": [highlight(p, find_spans(p, words)) for p in text.splitlines() if p.strip()],
                # 本文がどの記事にもなければ、代表記事の本文を取りに行ける
                "fetch_id": lead["id"] if lead and not src and lead["kind"] != "sns_post"
                and lead["url"].startswith(("http://", "https://")) else None,
                "fetch_blocked": bool(lead) and not lead["fetch_manual"],     # 台帳で fetch.manual: false
                "fetch_error": fetch_error_ja(lead["fetch_error"]) if lead and lead["fetch_error"] else None}
