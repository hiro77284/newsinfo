"""確認待ちの画面: 詳細（分類の理由・本文の抜粋）、JSON での承認・却下・取り消し、印、見出しの日本語訳."""
import json
import re
from html import unescape

import httpx
import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from newsinfo.detail import excerpts  # noqa: E402
from newsinfo.discard import discard_article  # noqa: E402
from newsinfo.llm import LlmConfig, LlmStats, OllamaClient, is_foreign_title, run_titles, title_ja  # noqa: E402
from newsinfo.rawstore import RawStore  # noqa: E402
from newsinfo.runner import CollectStats, DomainThrottle, fetch_bodies, make_client  # noqa: E402
from newsinfo.sources import load_sources, sync_sources  # noqa: E402
from newsinfo.stories import _merge, assign_stories, marks_of, set_mark, set_title  # noqa: E402
from newsinfo.themes import assign_cases  # noqa: E402
from newsinfo.web import create_app  # noqa: E402

from test_step2 import BODY_EU, art, story_of  # noqa: E402
from test_web import web  # noqa: E402,F401

JS = {"accept": "application/json"}


def plain(segs):
    return "".join(s for s, _ in segs)


def test_excerpts():
    body = "あ" * 500 + "ＥＵは㌔単位で制裁を決めた。" + "い" * 500 + "再び制裁に触れた。" + "う" * 500
    ex = excerpts(body, ["EU", "制裁"])
    assert len(ex) == 2                                          # 近い EU と制裁は1か所にまとまる
    assert [s for s, hit in ex[0] if hit] == ["ＥＵ", "制裁"]      # 全角・長さの変わる文字があっても元の文字で印を付ける
    assert plain(ex[0]).startswith("…あ") and plain(ex[0]).endswith("い…")
    assert plain(excerpts("冒頭の文。" + "あ" * 500, ["ない語"])[0]).startswith("冒頭の文。")
    assert excerpts("", ["EU"]) == []
    many = excerpts("EU の話。" * 500, ["EU"])                    # 当たりが多くても長くなりすぎず、同じ所を繰り返さない
    assert len(many) == 3 and all(len(plain(e)) < 700 for e in many)
    assert sum(len(plain(e).strip("…")) for e in many) <= 3 * 460


@pytest.fixture
def pend(web, conn):  # noqa: F811
    """(画面, テーマ ukraine の番号, 確認待ちの記事群)."""
    c, ids = web
    uk = conn.execute("SELECT id FROM cases WHERE theme_key='ukraine'").fetchone()[0]
    return c, uk, story_of(conn, ids["ja"])


def state(conn, uk, sid):
    return conn.execute("SELECT state FROM case_stories WHERE case_id=? AND story_id=?", (uk, sid)).fetchone()[0]


def test_detail(pend):
    c, uk, sid = pend
    html = c.get("/review?case=ukraine").text
    d = unescape(re.search(rf'<section id="d-{sid}".*?</section>', html, re.S).group(0))
    assert "キーワード「ウクライナ」" in d and "本文 3 回" in d and "（20 点以上なら自動で付く）" in d
    assert "<mark>ウクライナ</mark>への支援" in d and "本文の抜粋" in d


def test_headline_only_uses_summary(pend, conn):
    c, uk, _ = pend
    aid = art(conn, "https://example-wire.com/h", "停戦協議の見通し", source="wire")
    conn.execute("UPDATE articles SET summary='ウクライナ政府は<b>声明</b>。ウクライナ' WHERE id=?", (aid,))
    assign_stories(conn)
    assign_cases(conn)
    html = c.get("/review").text
    d = re.search(rf'<section id="d-{story_of(conn, aid)}".*?</section>', html, re.S).group(0)
    assert "フィードの説明文" in d and "&lt;b&gt;声明" in d and "本文を読む" not in d


def test_decide_json_and_undo(pend, conn):
    c, uk, sid = pend
    before = conn.execute("SELECT last_story_at FROM cases WHERE id=?", (uk,)).fetchone()[0]
    key = {"case_id": uk, "story_id": sid}
    r = c.post("/decide", data={**key, "accept": 1}, headers=JS)
    assert r.status_code == 200 and r.json()["ok"] and state(conn, uk, sid) == "accepted"
    assert c.post("/decide/undo", data=key, headers=JS).json()["ok"] and state(conn, uk, sid) == "pending"
    assert conn.execute("SELECT last_story_at FROM cases WHERE id=?", (uk,)).fetchone()[0] == before
    assert c.post("/decide/undo", data=key, headers=JS).status_code == 409      # 戻すものがない
    # 開いている間にまとめられて消えた記事群
    r = c.post("/decide", data={**key, "story_id": 99999, "accept": 1}, headers=JS)
    assert r.status_code == 404 and not r.json()["ok"]


def test_marks(pend, conn):
    c, uk, sid = pend
    r = c.post("/mark", data={"story_id": sid, "mark": "later", "on": 1}, headers=JS)
    assert r.json()["ok"] and marks_of(conn, sid) == ["later"]
    c.post("/decide", data={"case_id": uk, "story_id": sid, "accept": 0})       # 却下しても印は残る
    assert "EU、対ロ制裁で合意" in c.get("/marks?mark=later").text
    assert "EU、対ロ制裁で合意" not in c.get("/marks").text
    r = c.post("/mark", data={"story_id": sid, "mark": "later", "on": 0, "ret": f"/g/{sid}"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith(f"/g/{sid}?") and marks_of(conn, sid) == []
    assert c.post("/mark", data={"story_id": sid, "mark": "x", "on": 1}, headers=JS).status_code == 400
    assert c.post("/mark", data={"story_id": 99999, "mark": "star", "on": 1}, headers=JS).status_code == 400


def test_marks_survive_merge(web, conn):  # noqa: F811
    _, ids = web
    a, b = sorted((story_of(conn, ids["ja"]), story_of(conn, ids["other"])))
    set_mark(conn, a, "star", True)
    set_mark(conn, b, "star", True)
    set_mark(conn, b, "later", True)
    _merge(conn, a, b)
    conn.commit()
    assert marks_of(conn, a) == ["star", "later"]


def test_title_translation(web, conn):  # noqa: F811
    c, ids = web
    assert is_foreign_title("EU agrees") and not is_foreign_title("EU、合意") and not is_foreign_title(None)
    sid, other = story_of(conn, ids["eu"]), story_of(conn, ids["other"])
    seen, answers = [], ["ＥＵ、対ロ制裁で合意", "not Japanese", "新しい見出し"]

    def handler(req):
        seen.append(json.loads(req.content)["messages"][1]["content"])
        return httpx.Response(200, json={"message": {"content": json.dumps({"title_ja": answers.pop(0)})}})

    def run():
        lc, st = LlmConfig(url="http://ollama"), LlmStats()
        run_titles(conn, OllamaClient(lc, transport=httpx.MockTransport(handler)), lc, st)
        return st.titles, st.errors

    # 確認待ち（英語の1件）だけを訳す。日本語の見出し・確認待ちでないものは訳さない
    assert run() == (1, 0) and seen == ["見出し: EU agrees sanctions on Russia"]
    assert "ＥＵ、対ロ制裁で合意" in c.get("/review").text
    assert run() == (0, 0)
    # 訳になっていない応答は保存せず、すぐには再試行しない
    set_mark(conn, other, "star", True)
    assert run() == (0, 1) and run() == (0, 0) and title_ja(conn, other, "Fukuoka prosecutors") is None
    # 見出しが変わったら前の訳は出さず、訳し直す
    set_title(conn, ids["eu"], "EU deal")
    assert title_ja(conn, sid, "EU deal") is None
    assert run() == (1, 0) and title_ja(conn, sid, "EU deal") == "新しい見出し"


def test_fetch_body(web, conn, cfg):  # noqa: F811
    """見出しだけの情報源でも、選んだ1記事の本文を取りに行ける。断られたら見出しのみのまま、自動では再試行しない."""
    calls = []
    page = f"<html><body><article>{''.join(f'<p>第{i}段落。{BODY_EU}</p>' for i in range(3))}</article></body></html>"

    def handler(req):
        calls.append(str(req.url))
        code = {"/ok": 200, "/gone": 404}.get(req.url.path, 403)
        return httpx.Response(code, content=page.encode(), headers={"content-type": "text/html; charset=utf-8"})

    c = TestClient(create_app(cfg, fetch_transport=httpx.MockTransport(handler)))
    uk = conn.execute("SELECT id FROM cases WHERE theme_key='ukraine'").fetchone()[0]
    ids = {k: art(conn, f"https://example-wire.com/{k}", f"ウクライナ {k} の見通し", source="wire")
           for k in ("ok", "ng", "gone")}
    assign_stories(conn)
    assign_cases(conn)

    def section(aid, url="/review"):
        return re.search(rf'<section id="d-{story_of(conn, aid)}".*?</section>', c.get(url).text, re.S).group(0)

    def row(aid):
        return conn.execute("SELECT status, fetch_error FROM articles WHERE id=?", (aid,)).fetchone()

    assert f'action="/a/{ids["ok"]}/fetch"' in section(ids["ok"])
    r = c.post(f"/a/{ids['ok']}/fetch", headers=JS)
    assert r.status_code == 200 and r.json() == {"ok": True, "msg": "本文を保存しました"}
    assert row(ids["ok"])["status"] == "ok"
    d = section(ids["ok"], f"/review?story={story_of(conn, ids['ok'])}")       # 差し替え用: 全文が出る
    assert "<h3>本文</h3>" in d and d.count("<mark>ウクライナ</mark>への支援") == 9 and "/fetch" not in d
    assert "本文の抜粋" in section(ids["ok"]) and f'href="/a/{ids["ok"]}"' in section(ids["ok"])
    assert "画面の操作で取得" in c.get(f"/a/{ids['ok']}").text
    assert c.post(f"/a/{ids['ok']}/fetch", headers=JS).json()["ok"] and len(calls) == 1     # 二度押しでは取り直さない

    r = c.post(f"/a/{ids['ng']}/fetch", headers=JS)
    assert r.status_code == 502 and "断りました（HTTP 403）" in r.json()["msg"]
    assert tuple(row(ids["ng"])) == ("headline", "HTTP 403")
    d = section(ids["ng"])
    assert "前回は本文を取れませんでした" in d and "拡張から送る" in d and "/fetch" in d
    r = c.post(f"/a/{ids['gone']}/fetch", headers=JS)
    assert "ページがありません" in r.json()["msg"] and row(ids["gone"])["status"] == "deleted"
    n = len(calls)
    stats = CollectStats()
    fetch_bodies(conn, cfg, make_client(cfg, httpx.MockTransport(handler)), DomainThrottle(0), stats, RawStore(cfg.raw_dir))
    assert len(calls) == n
    discard_article(conn, ids["ng"])
    r = c.post(f"/a/{ids['ng']}/fetch", headers=JS)
    assert r.status_code == 400 and "破棄" in r.json()["msg"] and len(calls) == n
    assert c.post("/a/99999/fetch", headers=JS).status_code == 400


def test_fetch_disabled_by_source(web, conn, cfg):  # noqa: F811
    """台帳で fetch.manual: false の情報源は、ボタンを無効にし、直接呼ばれても取りに行かない."""
    calls = []
    c = TestClient(create_app(cfg, fetch_transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(403))))
    aid = art(conn, "https://example-wire.com/z", "ウクライナ z の見通し", source="wire")
    assign_stories(conn)
    assign_cases(conn)
    url = f"/review?story={story_of(conn, aid)}"
    assert f"/a/{aid}/fetch" in c.get(url).text
    text = cfg.sources_file.read_text(encoding="utf-8")
    cfg.sources_file.write_text(text.replace("{interval: 1h, body: false}", "{interval: 1h, body: false, manual: false}"),
                                encoding="utf-8")
    sync_sources(conn, load_sources(cfg.sources_file))
    html = c.get(url).text
    assert f"/a/{aid}/fetch" not in html and re.search(r'<button[^>]*nofetch"[^>]* disabled', html) and "拡張から送る" in html
    r = c.post(f"/a/{aid}/fetch", headers=JS)
    assert r.status_code == 400 and "断るサイト" in r.json()["msg"] and not calls
    cfg.sources_file.write_text(text, encoding="utf-8")      # 設定を消せば、また取りに行ける
    sync_sources(conn, load_sources(cfg.sources_file))
    assert f"/a/{aid}/fetch" in c.get(url).text


def test_fetch_disabled_for_excluded_url(web, conn, cfg):  # noqa: F811
    """exclude_urls に当たるページ（動画など）だけボタンを無効にする。同じ情報源のほかの記事は取りに行ける."""
    calls = []
    c = TestClient(create_app(cfg, fetch_transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(403))))
    video = art(conn, "https://bbc.com/news/videos/v1", "ウクライナ v の映像")
    page = art(conn, "https://bbc.com/news/p1", "ウクライナ p の見通し")
    assign_stories(conn)
    assign_cases(conn)
    html = c.get(f"/review?story={story_of(conn, video)}").text
    assert f"/a/{video}/fetch" not in html and "本文のないページ" in html and "断るサイト" not in html
    r = c.post(f"/a/{video}/fetch", headers=JS)
    assert r.status_code == 400 and "本文のないページ" in r.json()["msg"] and not calls
    assert f"/a/{page}/fetch" in c.get(f"/review?story={story_of(conn, page)}").text


def test_story_with_two_candidates_is_one_row(web, conn):  # noqa: F811
    """複数のテーマの確認待ちになった記事群は1行にまとめ、候補をまとめて・別々に決められる."""
    c, ids = web
    sid = story_of(conn, ids["ja"])
    eu, uk = (conn.execute("SELECT id FROM cases WHERE theme_key=?", (k,)).fetchone()[0] for k in ("eu", "ukraine"))
    conn.execute("UPDATE case_stories SET state='pending'")
    conn.commit()
    n = conn.execute("SELECT COUNT(DISTINCT story_id) FROM case_stories").fetchone()[0]
    # テーマで絞っても、ほかの候補も出す（絞ったテーマが先頭）
    for url, order in (("/review", [eu, uk]), ("/review?case=ukraine", [uk, eu])):
        html = c.get(url).text
        assert html.count(f'id="r-{sid}"') == 1
        d = re.search(rf'<section id="d-{sid}".*?</section>', html, re.S).group(0)
        assert re.findall(r'class="cand" data-cand="(\d+)"', d) == [str(i) for i in order]
        assert "<mark>ウクライナ</mark>" in d and "<mark>EU</mark>" in d
    assert f'<span id="total">{n}</span>' in c.get("/review").text
    assert f'<div class="n">{n}</div>' in c.get("/").text

    both = {"case_id": [eu, uk], "story_id": sid}
    assert "「EU」「ウクライナ」" in c.post("/decide", data={**both, "accept": 1}, headers=JS).json()["msg"]
    assert state(conn, eu, sid) == state(conn, uk, sid) == "accepted"
    assert c.post("/decide/undo", data=both, headers=JS).json()["ok"]
    assert state(conn, eu, sid) == state(conn, uk, sid) == "pending"
    # 1つでも見つからなければ、どれも決めない
    assert c.post("/decide", data={**both, "case_id": [eu, 999], "accept": 1}, headers=JS).status_code == 404
    assert state(conn, eu, sid) == "pending"
    # 片方を決めたら、残りの候補だけを出す
    c.post("/decide", data={"case_id": eu, "story_id": sid, "accept": 1})
    d = re.search(rf'<section id="d-{sid}".*?</section>', c.get("/review").text, re.S).group(0)
    assert re.findall(r'class="cand" data-cand="(\d+)"', d) == [str(uk)]


def test_attached_cases_are_shown_but_not_candidates(web, conn):  # noqa: F811
    """自動で付いた・承認したテーマ・事案は、候補とは別に出す。却下したものは出さない."""
    c, ids = web
    sid = story_of(conn, ids["ja"])
    eu, uk = (conn.execute("SELECT id FROM cases WHERE theme_key=?", (k,)).fetchone()[0] for k in ("eu", "ukraine"))

    def show(eu_state):
        conn.execute("UPDATE case_stories SET state='pending' WHERE case_id=?", (uk,))
        conn.execute("UPDATE case_stories SET state=? WHERE case_id=? AND story_id=?", (eu_state, eu, sid))
        conn.commit()
        d = re.search(rf'<section id="d-{sid}".*?</section>', c.get("/review").text, re.S).group(0)
        assert re.findall(r'class="cand" data-cand="(\d+)"', d) == [str(uk)]
        assert set(re.findall(r'name="case_id" value="(\d+)"', d)) == {str(uk)}      # 承認・却下の対象は候補だけ
        return d

    d = show("auto")
    has = d[d.index("すでに付いている"):]
    assert f'class="has" data-cand="{eu}"' in has and "自動" in has and "キーワード「EU」" in has
    assert "<mark>EU</mark>" not in d                            # 目立たせるのは、判断する候補の語だけ
    assert "承認" in show("accepted").split("すでに付いている")[1]
    assert "すでに付いている" not in show("rejected")
    # 手で付けたものは点数の代わりにそう書く
    conn.execute("UPDATE case_stories SET score=0, reason='手動' WHERE case_id=? AND story_id=?", (eu, sid))
    d = show("accepted")
    assert "手で付けた" in d and "キーワード「手動」" not in d
