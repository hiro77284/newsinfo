"""LLM を使う処理のまとめ役（newsinfo llm、タイマーで1時間おき）.

1. 埋め込み（全記事群、未作成のもの）
2. 分野の判定（直近7日の全記事群、見出しと冒頭だけ）→ categories: を書いたテーマに振り分け
3. 抽出（テーマ・事案に付いた記事群の代表記事）→ 注目対象の名寄せ
4. 埋め込みと注目対象による記事群のまとめ（日英をまたぐ同じ記事群）
5. 抽出した記事群を振り分け直す（注目対象の点数が加わる）
6. 確認待ち・印の付いた記事群の英語の見出しを日本語に訳す（確認待ちの一覧に併記する）
"""
from __future__ import annotations

import logging
import sqlite3

from .llm import LlmConfig, LlmStats, OllamaClient, latest_extract, run_classify, run_embeddings, run_extracts, run_titles
from .stories import merge_by_embedding
from .themes import assign_cases
from .watchlist import Matcher, tag_story

log = logging.getLogger(__name__)


def tag_new_stories(conn: sqlite3.Connection) -> int:
    """まだ振り分けていない記事群に、見出し（と抽出済みなら固有名詞）から注目対象を付ける."""
    m = Matcher.from_db(conn)
    if not m.items:
        return 0
    n = 0
    for s in conn.execute("""SELECT s.id, a.title FROM stories s LEFT JOIN articles a ON a.id=s.lead_article_id
                             WHERE s.matched_at IS NULL OR s.matched_at < s.updated_at""").fetchall():
        tag_story(conn, s["id"], latest_extract(conn, s["id"]), s["title"], m)
        n += 1
    conn.commit()
    return n


def run_llm(conn: sqlite3.Connection, lc: LlmConfig | None, client: OllamaClient | None = None,
            limit: int | None = None) -> LlmStats:
    st = LlmStats()
    if lc is None:
        st.skipped_reason = "LLM が未設定です（config.yaml の llm.url か環境変数 OLLAMA_URL）"
        return st
    client = client or OllamaClient(lc)
    try:
        try:
            names = client.models()
        except Exception as e:  # 接続できなければ次回に回す
            st.skipped_reason = f"Ollama に接続できません: {e}"
            return st
        if not client.has(names, lc.model):
            st.skipped_reason = f"Ollama にモデル {lc.model} がありません（ollama pull {lc.model}）"
            return st
        if lc.embed_model and client.has(names, lc.embed_model):
            run_embeddings(conn, client, lc.max_embeds, st)
        elif lc.embed_model:
            log.warning("埋め込みモデル %s がないため、日英をまたぐ記事群のまとめは行いません（ollama pull %s）",
                        lc.embed_model, lc.embed_model)
        classified = run_classify(conn, client, lc, st)
        if classified:
            # 分野が分かった記事群を振り分け直し、新しくテーマに付いたものを今回の抽出の対象にする
            conn.execute(f"UPDATE stories SET matched_at=NULL WHERE id IN ({','.join('?' * len(classified))})",
                         classified)
            conn.commit()
            assign_cases(conn, story_ids=classified)
        done = run_extracts(conn, client, lc, limit or lc.max_items, st)
        m = Matcher.from_db(conn)
        for sid in done:
            t = conn.execute("""SELECT a.title FROM stories s JOIN articles a ON a.id=s.lead_article_id
                                WHERE s.id=?""", (sid,)).fetchone()
            tag_story(conn, sid, latest_extract(conn, sid), t["title"] if t else None, m)
        conn.commit()
        st.merged = merge_by_embedding(conn)
        if done:
            conn.execute(f"UPDATE stories SET matched_at=NULL WHERE id IN ({','.join('?' * len(done))})", done)
            conn.commit()
        a = assign_cases(conn)
        st.assigned_auto, st.assigned_pending = a.auto, a.pending
        run_titles(conn, client, lc, st)   # 振り分けのあと（いま確認待ちになったものも訳す）
    finally:
        client.close()
    return st
