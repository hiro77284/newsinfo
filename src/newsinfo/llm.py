"""ローカル LLM（Ollama）: 記事群ごとの抽出（要旨・固有名詞・出来事・数値・未確定点）と埋め込み.

構想書 7.2・8章・12章。
- LLM にかけるのは、いずれかのテーマ・事案に（自動・確認待ち・承認で）付いた記事群の代表記事だけ。
- 埋め込みは全記事群に作る（軽い）。日英をまたぐ同じ記事群の判定（stories.merge_by_embedding）に使う。
- Ollama が止まっていても収集・振り分けは止まらない（未処理のまま次回に回る）。
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import struct
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx

from .stories import story_text
from .util import now_iso

log = logging.getLogger(__name__)
PROMPT_VERSION = "v1"

# 分野（広いテーマを categories: で指定するときに使う）。変えるときは CLASSIFY_VERSION を上げる
CATEGORIES = ["国際政治", "国内政治", "経済・企業", "経営・マーケティング", "安全保障・軍事", "社会・事件",
              "科学・技術", "教育・文化", "歴史・考古", "環境・災害", "健康・医療", "スポーツ・芸能", "その他"]
CLASSIFY_VERSION = "c3"
CLASSIFY_SCHEMA = {
    "type": "object",
    "properties": {"categories": {"type": "array", "items": {"type": "string", "enum": CATEGORIES},
                                  "maxItems": 2}},
    "required": ["categories"],
}
CLASSIFY_SYSTEM = (
    "報道記事の見出しと冒頭を読み、分野を JSON で返してください。categories は次の中から1つ、"
    "主題が2つにまたがるときだけ2つ: " + "、".join(CATEGORIES) + "。"
    "国際政治は外交・他国の政治・国際機関・紛争の交渉など。他国の戦闘そのものは安全保障・軍事。"
    "経営・マーケティングは、企業の経営戦略・事業再編・買収・経営再建・人事や組織・企業統治、"
    "人手不足や原材料高など企業の経営に響く問題とその対応、商品・ブランド・価格・広告・販売の戦略など。"
    "景気・物価・金利・為替・株価・貿易・財政など経済全体の動きは経済・企業。"
    "企業の不祥事の捜査や裁判は社会・事件、製品や技術そのものの紹介は科学・技術。"
    "歴史・考古は、過去の時代の出来事・人物・史料・遺跡・出土品の調査や研究、新しい発見や学説など。"
    "歴史認識をめぐる外交は国際政治、学校の歴史教育や芸術・文化の催しは教育・文化、"
    "最近の事件の捜査や裁判は社会・事件。IT などの技術は科学・技術。"
)
CLASSIFY_INPUT_CHARS = 600

EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "summary_ja": {"type": "string"},
        "people": {"type": "array", "items": {"type": "string"}},
        "organizations": {"type": "array", "items": {"type": "string"}},
        "places": {"type": "array", "items": {"type": "string"}},
        "events": {"type": "array", "items": {
            "type": "object",
            "properties": {"date": {"type": "string"}, "text": {"type": "string"}},
            "required": ["date", "text"]}},
        "numbers": {"type": "array", "items": {
            "type": "object",
            "properties": {"item": {"type": "string"}, "value": {"type": "string"}},
            "required": ["item", "value"]}},
        "uncertain": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary_ja", "people", "organizations", "places", "events", "numbers", "uncertain"],
}

EXTRACT_SYSTEM = (
    "あなたは報道記事を整理するアシスタントです。与えられた記事を読み、JSON だけを返してください。"
    "記事に書かれていないことは推測で書かないこと。"
    "summary_ja: 記事の要旨を日本語で3文以内（英語の記事も日本語で）。"
    "people: 記事に出てくる人名（日本語の記事は日本語表記、英語の記事は英語表記のまま）。"
    "organizations: 国の機関・企業・政党・国際機関などの組織名。"
    "places: 国名・地名。"
    "events: 記事に書かれた出来事を、起きた日付（YYYY-MM-DD、分からなければ空文字）と日本語の短い説明で。最大5件。"
    "numbers: 死傷者数・金額・人数などの数値を「項目」と「値（単位付き）」で。最大5件。"
    "uncertain: 「調査中」「〜とみられる」など、まだ確定していないと書かれている点を日本語で。最大3件。"
    "該当するものがなければ空配列。"
)

# 英語の見出しの日本語訳（確認待ちの一覧に併記する）。訳し方を変えたら TITLE_VERSION を上げる
TITLE_VERSION = "t1"
TITLE_SCHEMA = {"type": "object", "properties": {"title_ja": {"type": "string"}}, "required": ["title_ja"]}
TITLE_SYSTEM = (
    "英語のニュースの見出しを、日本語の新聞の見出しのように短く訳し、JSON で返してください。"
    "見出しに書かれていないことを足さない。意味を落とさない。"
    "人名・地名・組織名は日本の報道で一般的な表記にし、分からないものは英語のまま残す。"
)

KEYWORDS_SCHEMA = {
    "type": "object",
    "properties": {"keywords": {"type": "array", "items": {"type": "string"}, "maxItems": 6}},
    "required": ["keywords"],
}
KEYWORDS_SYSTEM = (
    "日本語で書かれたニュースの事案の名前とキーワードを読み、同じ事案を報じる英語の記事を探すための英語のキーワードを"
    "JSON で返してください。keywords は適切な順に3〜6個。"
    "BBC やロイターの見出し・本文に実際に出てくる言い方にすること。1個は1〜3語の短い語句で、文にしない。"
    "記事の中の文字列とそのまま照合するので、複数形など記事でよく使う形で書く（例: 制裁 → sanctions）。"
    "人名・組織名・地名は英語の報道での一般的なつづりにする。"
    "government、meeting、economy のように、それだけでは無関係な記事にも当たる広い語は入れない。"
    "英字で書き、日本語・ローマ字読み・説明は入れない。"
)
SUGGEST_TIMEOUT = 60.0      # 画面で待つので、定期処理（LlmConfig.timeout）より短くする


@dataclass
class LlmConfig:
    url: str
    model: str = "qwen3:8b"
    embed_model: str | None = "bge-m3"
    num_ctx: int = 8192
    max_input_chars: int = 5000
    timeout: float = 180.0
    max_items: int = 100        # 1回あたりの抽出の上限（溢れた分は次回）
    max_embeds: int = 500       # 1回あたりの埋め込みの上限
    max_classify: int = 300     # 1回あたりの分野判定の上限（見出しと冒頭だけなので軽い）
    max_titles: int = 300       # 1回あたりの見出しの翻訳の上限

    @classmethod
    def from_config(cls, cfg) -> "LlmConfig | None":
        c = dict(cfg.llm or {})
        url = c.get("url") or os.environ.get("OLLAMA_URL")
        if not url or c.get("enabled") is False:
            return None
        return cls(url=url.rstrip("/"), model=c.get("model", "qwen3:8b"),
                   embed_model=c.get("embed_model", "bge-m3") or None,
                   num_ctx=int(c.get("num_ctx", 8192)), max_input_chars=int(c.get("max_input_chars", 5000)),
                   timeout=float(c.get("timeout", 180)), max_items=int(c.get("max_items", 100)),
                   max_embeds=int(c.get("max_embeds", 500)), max_classify=int(c.get("max_classify", 300)),
                   max_titles=int(c.get("max_titles", 300)))


class OllamaClient:
    def __init__(self, lc: LlmConfig, transport: httpx.BaseTransport | None = None):
        self.lc = lc
        self.client = httpx.Client(timeout=httpx.Timeout(lc.timeout, connect=10.0), transport=transport)

    def models(self) -> set[str]:
        r = self.client.get(f"{self.lc.url}/api/tags")
        r.raise_for_status()
        return {m.get("name") for m in r.json().get("models", []) if m.get("name")}

    @staticmethod
    def has(names: set[str], model: str) -> bool:
        return model in names or f"{model}:latest" in names

    def chat_json(self, system: str, user: str, schema: dict) -> dict:
        body = {
            "model": self.lc.model, "stream": False, "think": False, "format": schema,
            "options": {"temperature": 0.1, "num_ctx": self.lc.num_ctx},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        r = self.client.post(f"{self.lc.url}/api/chat", json=body)
        r.raise_for_status()
        return json.loads(r.json().get("message", {}).get("content", ""))

    def embed(self, texts: list[str]) -> list[list[float]]:
        r = self.client.post(f"{self.lc.url}/api/embed", json={"model": self.lc.embed_model, "input": texts})
        r.raise_for_status()
        return r.json()["embeddings"]

    def close(self):
        self.client.close()


def suggest_keywords(client: OllamaClient, name: str, keywords: list[str], theme: str = "",
                     known: list[str] | None = None) -> list[str]:
    """事案の名前と日本語のキーワードから、英語のキーワードの候補を出す（人が見て直す前提。保存はしない）.

    known（親テーマのキーワードなど）と、入力済みのキーワードは候補から除く。
    """
    def norm(w: str) -> str:
        return unicodedata.normalize("NFKC", w).lower().strip()

    lines = [f"テーマ: {theme}"] if theme else []
    lines += [f"事案の名前: {name}"] if name else []
    lines += [f"キーワード: {'、'.join(keywords)}"] if keywords else []
    res = client.chat_json(KEYWORDS_SYSTEM, "\n".join(lines), KEYWORDS_SCHEMA)
    seen = {norm(w) for w in [*keywords, *(known or [])]}
    out = []
    for w in res.get("keywords") or []:
        w = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(w)).replace("’", "'")).strip(" .\"'")
        # 英数字の語句だけ（日本語混じり・カンマ入り・文のように長いものは捨てる）
        if not re.fullmatch(r"[A-Za-z0-9À-ɏ][A-Za-z0-9À-ɏ .&'\-]*", w) or not re.search(r"[A-Za-z]{2}", w):
            continue
        if len(w.split()) > 5 or norm(w) in seen:
            continue
        seen.add(norm(w))
        out.append(w)
    return out[:6]


# ---- 埋め込みの保存形式（float32 の配列） ----

def pack(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack(b: bytes) -> list[float]:
    return list(struct.unpack(f"<{len(b) // 4}f", b))


# ---- 処理 ----

@dataclass
class LlmStats:
    extracted: int = 0
    classified: int = 0
    titles: int = 0
    embedded: int = 0
    errors: int = 0
    merged: int = 0
    assigned_auto: int = 0
    assigned_pending: int = 0
    skipped_reason: str | None = None


def _exists(conn: sqlite3.Connection, story_id: int) -> bool:
    """対象を選んだあと、処理の順番が来るまでに破棄されていないか."""
    return conn.execute("SELECT 1 FROM stories WHERE id=?", (story_id,)).fetchone() is not None


def embed_text(conn: sqlite3.Connection, story_id: int) -> str:
    title, body = story_text(conn, story_id, limit=1200)
    return f"{title}\n{body}"


def pending_embeds(conn: sqlite3.Connection, limit: int) -> list[int]:
    return [r["id"] for r in conn.execute(
        "SELECT id FROM stories WHERE embedding IS NULL ORDER BY first_published_at DESC LIMIT ?", (limit,))]


def pending_extracts(conn: sqlite3.Connection, model: str, limit: int) -> list[int]:
    """テーマ・事案に付いた（却下以外の）記事群で、まだ抽出していないもの。新しい順."""
    return [r["id"] for r in conn.execute(
        """SELECT DISTINCT s.id FROM stories s JOIN case_stories cs ON cs.story_id=s.id
           WHERE cs.state != 'rejected'
             AND NOT EXISTS (SELECT 1 FROM llm_results r WHERE r.story_id=s.id AND r.task='extract'
                             AND r.model=? AND r.prompt_version=?
                             AND (r.result IS NOT NULL OR r.created_at > ?))   -- 失敗したものは1日おいて再試行
           ORDER BY s.first_published_at DESC LIMIT ?""",
        (model, PROMPT_VERSION, (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(), limit))]


def save_result(conn, story_id: int, task: str, model: str, result: dict | None, error: str | None) -> None:
    _save(conn, story_id, task, model, PROMPT_VERSION, result, error)


def _save(conn, story_id: int, task: str, model: str, version: str, result: dict | None, error: str | None) -> None:
    conn.execute(
        """INSERT INTO llm_results (story_id, task, model, prompt_version, result, error, created_at)
           SELECT ?,?,?,?,?,?,? WHERE EXISTS (SELECT 1 FROM stories WHERE id=?)   -- 応答を待つ間に破棄されたら残さない
           ON CONFLICT(story_id, task, model, prompt_version) DO UPDATE SET result=excluded.result,
             error=excluded.error, created_at=excluded.created_at""",
        (story_id, task, model, version,
         json.dumps(result, ensure_ascii=False) if result is not None else None, error, now_iso(), story_id))


def latest_extract(conn: sqlite3.Connection, story_id: int) -> dict | None:
    r = conn.execute("""SELECT result FROM llm_results WHERE story_id=? AND task='extract' AND result IS NOT NULL
                        ORDER BY created_at DESC LIMIT 1""", (story_id,)).fetchone()
    return json.loads(r["result"]) if r else None


def story_categories(conn: sqlite3.Connection, story_id: int) -> set[str]:
    r = conn.execute("""SELECT result FROM llm_results WHERE story_id=? AND task='classify' AND result IS NOT NULL
                        ORDER BY created_at DESC LIMIT 1""", (story_id,)).fetchone()
    return set(json.loads(r["result"]).get("categories") or []) if r else set()


def pending_classify(conn: sqlite3.Connection, model: str, limit: int, days: int = 7) -> list[int]:
    """分野をまだ判定していない記事群（直近 days 日、新しい順）."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    retry = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    return [r["id"] for r in conn.execute(
        """SELECT s.id FROM stories s WHERE s.last_published_at >= ?
             AND NOT EXISTS (SELECT 1 FROM llm_results r WHERE r.story_id=s.id AND r.task='classify'
                             AND r.model=? AND r.prompt_version=? AND (r.result IS NOT NULL OR r.created_at > ?))
           ORDER BY s.first_published_at DESC LIMIT ?""", (since, model, CLASSIFY_VERSION, retry, limit))]


def run_classify(conn: sqlite3.Connection, client: OllamaClient, lc: LlmConfig, stats: LlmStats) -> list[int]:
    """分野を判定し、判定した記事群の id を返す（このあと振り分け直す）."""
    done = []
    for sid in pending_classify(conn, lc.model, lc.max_classify):
        if not _exists(conn, sid):
            continue
        title, body = story_text(conn, sid, limit=CLASSIFY_INPUT_CHARS)
        try:
            res = client.chat_json(CLASSIFY_SYSTEM, f"見出し: {title}\n冒頭:\n{body}", CLASSIFY_SCHEMA)
            cats = [c for c in res.get("categories") or [] if c in CATEGORIES][:2]
            _save(conn, sid, "classify", lc.model, CLASSIFY_VERSION, {"categories": cats}, None)
            stats.classified += 1
            done.append(sid)
        except httpx.TransportError as e:
            stats.errors += 1
            log.warning("Ollama との接続が切れました（次回に回します）: %s", e)
            break
        except Exception as e:  # noqa: BLE001
            _save(conn, sid, "classify", lc.model, CLASSIFY_VERSION, None, str(e)[:500])
            stats.errors += 1
        conn.commit()
    return done


# ---- 英語の見出しの日本語訳 ----

_JA = re.compile(r"[\u3041-\u30ff\u3400-\u9fff]")


def is_foreign_title(title: str | None) -> bool:
    """日本語を含まない、英字の見出しか."""
    return bool(title) and not _JA.search(title) and re.search(r"[A-Za-z]{2}", title) is not None


def title_ja(conn: sqlite3.Connection, story_id: int, title: str | None) -> str | None:
    """見出しの日本語訳。見出しがあとで変わっていたら（訳し直すまで）出さない."""
    if not is_foreign_title(title):
        return None
    r = conn.execute("""SELECT result FROM llm_results WHERE story_id=? AND task='title_ja' AND result IS NOT NULL
                        ORDER BY created_at DESC LIMIT 1""", (story_id,)).fetchone()
    res = json.loads(r["result"]) if r else {}
    return res.get("title_ja") if res.get("src") == title else None


def pending_titles(conn: sqlite3.Connection, model: str, limit: int) -> list[tuple[int, str]]:
    """確認待ちか印の付いた記事群のうち、英語の見出しをまだ訳していないもの。新しい順."""
    retry = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()   # 失敗したものは1日おいて再試行
    out = []
    for r in conn.execute(
            """SELECT s.id, s.title, l.result, l.created_at AS tried FROM stories s
               LEFT JOIN llm_results l ON l.story_id=s.id AND l.task='title_ja' AND l.model=? AND l.prompt_version=?
               WHERE s.id IN (SELECT story_id FROM case_stories WHERE state='pending'
                              UNION SELECT story_id FROM story_marks)
               ORDER BY s.first_published_at DESC""", (model, TITLE_VERSION)):
        if not is_foreign_title(r["title"]):
            continue
        if r["tried"] and (json.loads(r["result"]).get("src") == r["title"] if r["result"] else r["tried"] > retry):
            continue
        out.append((r["id"], r["title"]))
        if len(out) >= limit:
            break
    return out


def run_titles(conn: sqlite3.Connection, client: OllamaClient, lc: LlmConfig, stats: LlmStats) -> None:
    for sid, title in pending_titles(conn, lc.model, lc.max_titles):
        try:
            res = client.chat_json(TITLE_SYSTEM, f"見出し: {title}", TITLE_SCHEMA)
            ja = " ".join(str(res.get("title_ja") or "").split())
            if not _JA.search(ja) or len(ja) > 300:
                raise ValueError(f"日本語の見出しになっていません: {ja[:100]}")
            _save(conn, sid, "title_ja", lc.model, TITLE_VERSION, {"src": title, "title_ja": ja}, None)
            stats.titles += 1
        except httpx.TransportError as e:
            stats.errors += 1
            log.warning("Ollama との接続が切れました（次回に回します）: %s", e)
            break
        except Exception as e:  # noqa: BLE001
            _save(conn, sid, "title_ja", lc.model, TITLE_VERSION, None, str(e)[:500])
            stats.errors += 1
        conn.commit()


def run_embeddings(conn: sqlite3.Connection, client: OllamaClient, limit: int, stats: LlmStats,
                   batch: int = 16) -> None:
    ids = pending_embeds(conn, limit)
    for i in range(0, len(ids), batch):
        chunk = [sid for sid in ids[i:i + batch] if _exists(conn, sid)]
        if not chunk:
            continue
        vecs = client.embed([embed_text(conn, sid) for sid in chunk])
        for sid, v in zip(chunk, vecs):
            conn.execute("UPDATE stories SET embedding=? WHERE id=?", (pack(v), sid))
        stats.embedded += len(chunk)
        conn.commit()


def run_extracts(conn: sqlite3.Connection, client: OllamaClient, lc: LlmConfig, limit: int,
                 stats: LlmStats) -> list[int]:
    """抽出を行い、処理した記事群の id を返す（このあと名寄せと振り分け直しに使う）."""
    done = []
    for sid in pending_extracts(conn, lc.model, limit):
        if not _exists(conn, sid):
            continue
        title, body = story_text(conn, sid, limit=lc.max_input_chars)
        t0 = time.monotonic()
        try:
            res = client.chat_json(EXTRACT_SYSTEM, f"見出し: {title}\n本文:\n{body}", EXTRACT_SCHEMA)
            save_result(conn, sid, "extract", lc.model, res, None)
            stats.extracted += 1
            done.append(sid)
            log.info("抽出 記事群 %d（%.1f秒）", sid, time.monotonic() - t0)
        except httpx.TransportError as e:
            stats.errors += 1
            log.warning("Ollama との接続が切れました（次回に回します）: %s", e)
            break
        except Exception as e:  # 1件の失敗（JSON が壊れているなど）で全体を止めない
            save_result(conn, sid, "extract", lc.model, None, str(e)[:500])
            stats.errors += 1
            log.warning("抽出に失敗 記事群 %d: %s", sid, e)
        conn.commit()
    return done
