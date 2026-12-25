"""Step 3: 注目対象の名寄せ・LLM 抽出（Ollama はモック）・埋め込みによる記事群の統合・日次まとめ."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from newsinfo import llm
from newsinfo.digest import build_digest
from newsinfo.llm import LlmConfig, OllamaClient, latest_extract
from newsinfo.pipeline import run_llm, tag_new_stories
from newsinfo.sources import load_sources, sync_sources
from newsinfo.stories import assign_stories, merge_by_embedding, split_article
from newsinfo.themes import ThemeDef, assign_cases, load_themes, score_text, sync_themes
from newsinfo.watchlist import Matcher, load_watchlist, sync_watchlist, unknown_names

from test_step2 import BODY_EU, BODY_OTHER, art, story_of

ROOT = Path(__file__).resolve().parents[1]

BODY_EN = ("European Union leaders agreed on Friday on a 20th package of sanctions against Russia, "
           "covering energy exports and financial transactions. The European Commission president said "
           "support for Ukraine would continue. ") * 4

WATCHLIST = """
entities:
  - id: org:eu
    names: [EU, 欧州連合, 欧州委員会, European Union, European Commission]
  - id: country:ru
    names: [ロシア, Russia]
  - id: country:ua
    names: [ウクライナ, Ukraine]
"""


def setup(conn, cfg, tmp_path):
    sync_sources(conn, load_sources(cfg.sources_file))
    p = tmp_path / "watchlist.yaml"
    p.write_text(WATCHLIST, encoding="utf-8")
    sync_watchlist(conn, load_watchlist(p))
    sync_themes(conn, [ThemeDef(key="eu", name="EU", keywords=["EU", "欧州連合", "European Union"],
                                entities=["org:eu"])])


def ollama(calls=None):
    """Ollama の API を真似る。制裁の記事は同じ向きのベクトル、それ以外は直交するベクトルを返す."""
    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if calls is not None:
            calls.append(path)
        if path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3:8b"}, {"name": "bge-m3:latest"}]})
        body = json.loads(req.content)
        if path == "/api/embed":
            vecs = []
            for t in body["input"]:
                if "sanction" in t or "制裁" in t:
                    vecs.append([1.0, 0.02, 0.0])
                else:
                    vecs.append([0.0, 1.0, 0.0])
            return httpx.Response(200, json={"embeddings": vecs})
        if path == "/api/chat":
            assert body["format"]["type"] == "object" and body["think"] is False
            if "categories" in body["format"]["properties"]:   # 分野の判定
                text = body["messages"][1]["content"]
                cats = ["国際政治"] if ("sanction" in text or "制裁" in text) else ["社会・事件"]
                return httpx.Response(200, json={"message": {"content": json.dumps({"categories": cats})}})
            res = {"summary_ja": "EU が対ロシア制裁の第20弾で合意した。", "people": [],
                   "organizations": ["European Commission", "Kremlin Watch"], "places": ["Russia"],
                   "events": [{"date": "2026-12-12", "text": "制裁で合意"}],
                   "numbers": [{"item": "制裁", "value": "第20弾"}], "uncertain": []}
            return httpx.Response(200, json={"message": {"content": json.dumps(res, ensure_ascii=False)}})
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def lc():
    return LlmConfig(url="http://ollama.test:11434")


def test_example_files_load():
    ents = load_watchlist(ROOT / "config" / "watchlist.example.yaml")
    ids = {e.id for e in ents}
    from newsinfo.themes import load_themes
    for t in load_themes(ROOT / "config" / "themes.example.yaml"):
        assert set(t.entities) <= ids, t.key


def test_matcher_word_boundary_and_japanese():
    m = Matcher([("org:eu", ["EU", "欧州連合"]), ("country:ru", ["Russia"])])
    assert m.match(["EU leaders meet"]) == {"org:eu"}
    assert m.match(["EUR/USD rises"]) == set()
    assert m.match(["欧州連合の首脳会議", "Russian forces"]) == {"org:eu"}   # Russian は Russia に当たらない
    assert m.match(["ＥＵ首脳"]) == {"org:eu"}                               # 全角も NFKC で一致


def test_entity_points():
    defn = {"keywords": ["欧州連合"], "exclude": [], "entities": ["org:eu", "country:ru", "country:ua"]}
    base = score_text(defn, "首脳会議が閉幕", "本文", set()).score
    s = score_text(defn, "首脳会議が閉幕", "本文", {"org:eu", "country:ru", "country:ua"})
    assert s.score - base == 4                                               # 1つ 2点、4点まで


def test_llm_extract_merge_and_digest(conn, cfg, tmp_path):
    setup(conn, cfg, tmp_path)
    ja = art(conn, "https://example-wire.com/eu-sanctions", "EU、対ロ制裁第20弾で合意", BODY_EU, source="wire")
    en = art(conn, "https://bbc.com/news/eu-sanctions", "EU agrees 20th sanctions package on Russia", BODY_EN)
    other = art(conn, "https://bbc.com/news/fukuoka", "Fukuoka prosecutors publish decisions", BODY_OTHER)
    assign_stories(conn)
    assert len({story_of(conn, ja), story_of(conn, en), story_of(conn, other)}) == 3   # 言語が違うと SimHash では別
    tag_new_stories(conn)
    assign_cases(conn)

    calls = []
    st = run_llm(conn, lc(), OllamaClient(lc(), transport=ollama(calls)))
    assert st.skipped_reason is None, st.skipped_reason
    assert st.embedded == 3
    assert st.extracted == 2          # EU テーマに付いた2つだけ（福岡の記事は抽出しない）
    assert st.merged == 1
    sid = story_of(conn, ja)
    assert story_of(conn, en) == sid and story_of(conn, other) != sid
    assert conn.execute("SELECT story_match FROM articles WHERE id=?", (max(ja, en),)).fetchone()[0] == "embedding"
    ents = {r[0] for r in conn.execute("SELECT entity_id FROM story_entities WHERE story_id=?", (sid,))}
    assert {"org:eu", "country:ru"} <= ents
    assert latest_extract(conn, sid)["summary_ja"].startswith("EU が")
    n_cs = conn.execute("SELECT COUNT(*) FROM case_stories WHERE story_id=?", (sid,)).fetchone()[0]
    assert n_cs == 1

    # 台帳にない名前（1件だけなので min_count=1 で確かめる）
    assert ("organizations", "Kremlin Watch", 1) in unknown_names(conn, min_count=1)

    # 2回目は何もしない（抽出済み・埋め込み済み）
    calls.clear()
    st2 = run_llm(conn, lc(), OllamaClient(lc(), transport=ollama(calls)))
    assert st2.extracted == 0 and st2.embedded == 0 and "/api/chat" not in calls

    subject, body = build_digest(conn, "Asia/Tokyo")
    assert "新しい記事群 1件" in subject
    assert "EU が対ロシア制裁" in body and "■ EU" in body

    # 誤ってまとめたときは外せる。外した記事は埋め込みでまとめ直さない
    new = split_article(conn, en)
    assert new != sid and story_of(conn, en) == new
    conn.execute("UPDATE stories SET embedding=(SELECT embedding FROM stories WHERE id=?) WHERE id=?", (sid, new))
    tag_new_stories(conn)
    assert merge_by_embedding(conn) == 0


def test_llm_unreachable_or_missing_model(conn, cfg, tmp_path):
    setup(conn, cfg, tmp_path)
    assert run_llm(conn, None).skipped_reason.startswith("LLM が未設定")

    def down(req):
        raise httpx.ConnectError("refused")
    st = run_llm(conn, lc(), OllamaClient(lc(), transport=httpx.MockTransport(down)))
    assert "接続できません" in st.skipped_reason

    def no_model(req):
        return httpx.Response(200, json={"models": [{"name": "llama3:8b"}]})
    st = run_llm(conn, lc(), OllamaClient(lc(), transport=httpx.MockTransport(no_model)))
    assert "ollama pull qwen3:8b" in st.skipped_reason


def test_broken_json_is_recorded_and_skipped(conn, cfg, tmp_path):
    setup(conn, cfg, tmp_path)
    art(conn, "https://bbc.com/news/eu", "EU agrees sanctions", BODY_EN)
    assign_stories(conn)
    tag_new_stories(conn)
    assign_cases(conn)

    def handler(req):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3:8b"}]})
        return httpx.Response(200, json={"message": {"content": "{broken"}})
    c = LlmConfig(url="http://ollama.test:11434", embed_model=None)
    st = run_llm(conn, c, OllamaClient(c, transport=httpx.MockTransport(handler)))
    assert st.extracted == 0 and st.errors == 2      # 分野判定と抽出の両方
    err = conn.execute("SELECT error FROM llm_results WHERE task='extract'").fetchone()[0]
    assert err
    # 失敗は1日おくまで再試行しない
    st = run_llm(conn, c, OllamaClient(c, transport=httpx.MockTransport(handler)))
    assert st.errors == 0


def test_title_entities_unescaped(conn, cfg):
    from newsinfo.db import _migrate
    from newsinfo.feeds import clean_html
    from newsinfo.util import unescape_all
    assert clean_html("Ukrainians in &amp;#39;tormented city&amp;#39;") == "Ukrainians in 'tormented city'"
    assert unescape_all("AT&T") == "AT&T" and unescape_all("Q&amp;A") == "Q&A"
    sync_sources(conn, load_sources(cfg.sources_file))
    aid = art(conn, "https://bbc.com/news/x", "Ukrainians in 'x'", BODY_EN)
    conn.execute("UPDATE articles SET title=? WHERE id=?", ("Ukrainians in &#39;tormented city&#39;", aid))
    _migrate(conn)          # 既存の DB に残った見出しを直す
    assert conn.execute("SELECT title FROM articles WHERE id=?", (aid,)).fetchone()[0] == "Ukrainians in 'tormented city'"


def test_feed_and_category_themes(conn, cfg, tmp_path):
    """広いテーマ: フィードの分類（feeds:）と LLM の分野判定（categories:）で、キーワードなしに振り分ける."""
    from newsinfo.themes import load_themes
    sync_sources(conn, load_sources(cfg.sources_file))
    th = tmp_path / "themes.yaml"
    th.write_text("""themes:
  - id: world
    name: 国際政治
    feeds: ["bbc:World"]
    categories: [国際政治]
    keywords: {exclude: [Fukuoka]}
""", encoding="utf-8")
    sync_themes(conn, load_themes(th))
    world = art(conn, "https://bbc.com/news/world-1", "Leaders meet in Geneva", BODY_EN)
    conn.execute("UPDATE articles SET feed_url=? WHERE id=?", ("https://feeds.bbci.co.uk/news/world/rss.xml", world))
    fuk = art(conn, "https://bbc.com/news/world-2", "Fukuoka prosecutors", BODY_OTHER)
    conn.execute("UPDATE articles SET feed_url=? WHERE id=?", ("https://feeds.bbci.co.uk/news/world/rss.xml", fuk))
    ja = art(conn, "https://example-wire.com/eu", "EU、対ロ制裁第20弾で合意", BODY_EU, source="wire")
    conn.commit()
    assign_stories(conn)
    assign_cases(conn)
    wid = conn.execute("SELECT id FROM cases WHERE theme_key='world'").fetchone()[0]

    def state(aid):
        r = conn.execute("SELECT state FROM case_stories WHERE case_id=? AND story_id=?",
                         (wid, story_of(conn, aid))).fetchone()
        return r[0] if r else None
    assert state(world) == "auto"          # BBC World フィードの記事
    assert state(fuk) is None              # 除外語が見出しにある
    assert state(ja) is None               # まだ分野を判定していない

    c = LlmConfig(url="http://ollama.test:11434", embed_model=None)
    st = run_llm(conn, c, OllamaClient(c, transport=ollama()))
    assert st.classified == 3
    assert state(ja) == "auto"             # LLM が「国際政治」と判定
    assert st.extracted >= 2               # 新しく付いた記事群も今回の抽出の対象


def test_theme_needs_some_condition(tmp_path):
    import pytest
    from newsinfo.themes import load_themes
    p = tmp_path / "t.yaml"
    p.write_text("themes:\n  - id: x\n    name: X\n", encoding="utf-8")
    with pytest.raises(ValueError, match="どれかが必要"):
        load_themes(p)
    p.write_text("themes:\n  - id: x\n    name: X\n    categories: [政治]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="使えない分野"):
        load_themes(p)


def test_reclassify_after_category_change(conn, cfg, tmp_path):
    """分野の一覧を変えて CLASSIFY_VERSION を上げると、前の版で判定済みの記事群も判定し直して振り分ける."""
    p = tmp_path / "history.yaml"
    p.write_text("themes:\n  - id: history\n    name: 歴史研究\n    categories: [歴史・考古]\n", encoding="utf-8")
    sync_themes(conn, load_themes(p))
    now = datetime.now(timezone.utc).isoformat()
    sid = conn.execute("""INSERT INTO stories (title, first_published_at, last_published_at, created_at, updated_at)
                          VALUES ('古墳から銅鏡が出土', ?, ?, ?, ?)""", (now, now, now, now)).lastrowid
    llm._save(conn, sid, "classify", "qwen3:8b", "c1", {"categories": ["教育・文化"]}, None)
    conn.execute("UPDATE llm_results SET created_at=?", ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),))
    conn.commit()

    def handler(req):
        return httpx.Response(200, json={"message": {"content": json.dumps({"categories": ["歴史・考古"]})}})

    lc = llm.LlmConfig(url="http://ollama")
    client = llm.OllamaClient(lc, transport=httpx.MockTransport(handler))
    done = llm.run_classify(conn, client, lc, llm.LlmStats())
    assert done == [sid]
    assert llm.story_categories(conn, sid) == {"歴史・考古"}
    assert assign_cases(conn, story_ids=done).auto == 1
    assert llm.pending_classify(conn, lc.model, 10) == []   # 同じ版では判定し直さない
