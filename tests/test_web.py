"""Web 画面: 表示・承認／却下・事案の作成・分割・手動登録."""
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html import unescape

import httpx
import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from newsinfo.digest import build_digest  # noqa: E402
from newsinfo.sources import load_sources, sync_sources  # noqa: E402
from newsinfo.store import add_version, insert_article  # noqa: E402
from newsinfo.stories import _merge, _refresh_story, assign_stories, split_article  # noqa: E402
from newsinfo.themes import ThemeDef, assign_cases, sync_themes  # noqa: E402
from newsinfo.web import _words, create_app, reassign  # noqa: E402

from test_step2 import BODY_EU, BODY_OTHER, art, story_of  # noqa: E402
from test_step3 import BODY_EN  # noqa: E402


@pytest.fixture
def web(conn, cfg):
    sync_sources(conn, load_sources(cfg.sources_file))
    sync_themes(conn, [ThemeDef(key="eu", name="EU", keywords=["EU", "欧州連合", "European Union"]),
                       ThemeDef(key="ukraine", name="ウクライナ", keywords=["ウクライナ", "Ukraine"],
                                auto=20, review=2)])
    ids = {
        "eu": art(conn, "https://bbc.com/news/eu", "EU agrees sanctions on Russia", BODY_EN),
        "ja": art(conn, "https://example-wire.com/eu", "EU、対ロ制裁で合意", BODY_EU, source="wire"),
        "other": art(conn, "https://bbc.com/news/fukuoka", "Fukuoka prosecutors", BODY_OTHER),
    }
    assign_stories(conn)
    assign_cases(conn)
    return TestClient(create_app(cfg)), ids


def test_pages(web, conn):
    c, ids = web
    r = c.get("/")
    assert r.status_code == 200 and "EU" in r.text and "確認待ち" in r.text
    assert c.get("/c/eu").status_code == 200
    assert "EU agrees sanctions" in c.get("/c/eu?days=1").text
    sid = story_of(conn, ids["eu"])
    r = c.get(f"/g/{sid}")
    assert r.status_code == 200 and "EU agrees sanctions" in r.text and "自動" in r.text
    assert c.get("/g/99999").status_code == 404
    assert "Fukuoka" in c.get("/search?q=Fukuoka").text
    assert c.get("/feeds").status_code == 200
    assert c.get("/add").status_code == 200
    assert c.get("/review").status_code == 200
    r = c.get("/favicon.ico")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")
    assert 'rel="icon"' in c.get("/").text


def test_article_body(web, conn):
    c, ids = web
    aid, sid = ids["eu"], story_of(conn, ids["eu"])
    assert f'class="btn" href="/a/{aid}"' in c.get(f"/g/{sid}").text
    first = conn.execute("SELECT id FROM article_versions WHERE article_id=?", (aid,)).fetchone()[0]
    r = c.get(f"/a/{aid}")
    assert r.status_code == 200 and BODY_EN[:60] in unescape(r.text)
    assert f'href="/g/{sid}"' in r.text and "この版を読む" not in r.text
    # 書き換わったら最新の版を出し、前の版も選べる。本文の HTML はそのまま文字として出す
    add_version(conn, aid, body="書き換え後の1段落目\n\n<script>alert(1)</script>", origin="browser")
    conn.commit()
    r = c.get(f"/a/{aid}")
    assert "<p>書き換え後の1段落目</p>" in r.text and f'href="/a/{aid}?v={first}"' in r.text
    assert "<script>" not in r.text and "&lt;script&gt;" in r.text
    r = c.get(f"/a/{aid}?v={first}")
    assert BODY_EN[:60] in unescape(r.text) and "古い版" in r.text
    # ほかの記事の版・ない記事
    assert c.get(f"/a/{ids['ja']}?v={first}").status_code == 404
    assert c.get("/a/99999").status_code == 404


def test_article_without_body(web, conn):
    c, _ = web
    aid = art(conn, "https://example-wire.com/headline", "見出しだけの記事", source="wire")
    conn.execute("UPDATE articles SET summary='フィードの説明' WHERE id=?", (aid,))
    conn.commit()
    assign_stories(conn)
    r = c.get(f"/a/{aid}")
    assert r.status_code == 200 and "本文は保存していません" in r.text and "フィードの説明" in r.text
    assert "本文を読む</a>" not in c.get(f"/g/{story_of(conn, aid)}").text


def test_review_decide(web, conn):
    c, ids = web
    sid = story_of(conn, ids["ja"])     # 「ウクライナ」は本文に出るが auto=20 なので確認待ち
    uk = conn.execute("SELECT id FROM cases WHERE theme_key='ukraine'").fetchone()[0]
    st = conn.execute("SELECT state FROM case_stories WHERE case_id=? AND story_id=?", (uk, sid)).fetchone()
    assert st and st[0] == "pending"
    assert "EU、対ロ制裁で合意" in c.get("/review?case=ukraine").text
    r = c.post("/decide", data={"case_id": uk, "story_id": sid, "accept": 1, "ret": "/review"},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/review")
    assert conn.execute("SELECT state FROM case_stories WHERE case_id=? AND story_id=?",
                        (uk, sid)).fetchone()[0] == "accepted"
    # 外部サイトからの送信は拒否
    r = c.post("/decide", data={"case_id": uk, "story_id": sid, "accept": 0},
               headers={"origin": "https://evil.example"})
    assert r.status_code == 403


def test_new_case_and_close(web, conn):
    c, _ = web
    r = c.post("/c/eu/new", data={"name": "対ロ制裁", "keywords": "制裁, sanctions", "exclude": "", "days": 30},
               follow_redirects=False)
    assert r.status_code == 303
    cid = conn.execute("SELECT id FROM cases WHERE name='対ロ制裁'").fetchone()[0]
    assert conn.execute("SELECT COUNT(*) FROM case_stories WHERE case_id=?", (cid,)).fetchone()[0] >= 1
    assert "対ロ制裁" in c.get(f"/c/{cid}?pending=1").text
    c.post(f"/c/{cid}/close")
    assert conn.execute("SELECT state FROM cases WHERE id=?", (cid,)).fetchone()[0] == "closed"
    # テーマは閉じられない
    c.post("/c/eu/close")
    assert conn.execute("SELECT state FROM cases WHERE theme_key='eu'").fetchone()[0] != "closed"


def test_split_and_manual_post(web, conn):
    c, ids = web
    # 2本を同じ記事群にまとめてから、片方を外す
    a, b = story_of(conn, ids["eu"]), story_of(conn, ids["other"])
    conn.execute("UPDATE articles SET story_id=? WHERE id=?", (a, ids["other"]))
    conn.execute("DELETE FROM case_stories WHERE story_id=?", (b,))
    conn.execute("DELETE FROM stories WHERE id=?", (b,))
    conn.commit()
    r = c.post(f"/g/{a}/split", data={"article_id": ids["other"]}, follow_redirects=False)
    assert r.status_code == 303
    assert story_of(conn, ids["other"]) != a

    r = c.post("/add/post", data={"platform": "x", "author": "テスト", "handle": "@t", "url": "",
                                  "posted_at": "", "body": "EU の首脳会議についての投稿です。"},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/g/")
    assert c.post("/add/url", data={"url": "javascript:alert(1)"}, follow_redirects=False).headers[
        "location"].startswith("/add")


def test_password(cfg, conn, monkeypatch):
    monkeypatch.setenv("NEWSINFO_WEB_PASSWORD", "pw")
    c = TestClient(create_app(cfg))
    assert c.get("/").status_code == 401
    assert c.get("/", auth=("user", "pw")).status_code == 200


def test_themes_sync_backfills(cfg, conn, tmp_path):
    from newsinfo.cli import main
    sync_sources(conn, load_sources(cfg.sources_file))
    art(conn, "https://bbc.com/news/eu", "EU agrees sanctions on Russia", BODY_EN)
    assign_stories(conn)
    th = tmp_path / "themes.yaml"
    th.write_text("themes:\n  - id: eu\n    name: EU\n    keywords: {any: [EU, European Union]}\n", encoding="utf-8")
    cy = tmp_path / "config.yaml"
    cy.write_text(f"data_dir: {cfg.data_dir}\nsources_file: {cfg.sources_file}\nthemes_file: {th}\n"
                  f"watchlist_file: {tmp_path / 'none.yaml'}\n", encoding="utf-8")
    assert main(["-c", str(cy), "themes", "sync"]) == 0
    n = conn.execute("""SELECT COUNT(*) FROM case_stories cs JOIN cases c ON c.id=cs.case_id
                        WHERE c.theme_key='eu' AND cs.state='auto'""").fetchone()[0]
    assert n == 1


# ---- 英語キーワードの候補と、事案のキーワードの変更 ----

def ollama(cfg, answer, seen=None):
    """Ollama の代わりに answer（キーワードの配列・例外・生の文字列）を返す Web 画面."""
    cfg.llm = {"url": "http://ollama"}

    def handler(req):
        if seen is not None:
            seen.append(json.loads(req.content)["messages"][1]["content"])
        if isinstance(answer, Exception):
            raise answer
        content = answer if isinstance(answer, str) else json.dumps({"keywords": answer})
        return httpx.Response(200, json={"message": {"content": content}})
    return TestClient(create_app(cfg, llm_transport=httpx.MockTransport(handler)))


def field(html: str, name: str) -> str:
    return unescape(re.search(rf'name="{name}"[^>]*value="([^"]*)"', html).group(1))


def test_words():
    assert _words("制裁, Russia sanctions　対ロ") == ["制裁", "Russia sanctions", "対ロ"]
    assert _words("制裁 sanctions、制裁\n禁輸") == ["制裁", "sanctions", "禁輸"]
    assert _words("石破 茂, EU", keep=["石破 茂"]) == ["石破 茂", "EU"]
    assert _words("Viktor Orbán") == ["Viktor Orbán"]
    assert _words(" , ") == []


def test_suggest_fills_form_without_saving(web, cfg, conn):
    seen = []
    c = ollama(cfg, ["sanctions", "Russia  sanctions", "Sanctions", "対ロ制裁", "European Union", "a, b"], seen)
    before = conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0]
    r = c.post("/c/eu/suggest", data={"name": "対ロ制裁", "keywords": "制裁", "exclude": "北朝鮮", "days": 14})
    assert r.status_code == 200
    # 重複・日本語・親テーマのキーワード・カンマ入りは除く
    assert field(r.text, "keywords") == "制裁, sanctions, Russia sanctions"
    assert (field(r.text, "name"), field(r.text, "exclude"), field(r.text, "days")) == ("対ロ制裁", "北朝鮮", "14")
    assert "対ロ制裁" in seen[0] and "制裁" in seen[0] and "EU" in seen[0]
    assert conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0] == before
    # 出した候補をそのまま送ると、語句が崩れずに登録される
    c.post("/c/eu/new", data={"name": "対ロ制裁", "keywords": field(r.text, "keywords"), "days": 30})
    d = json.loads(conn.execute("SELECT definition FROM cases WHERE name='対ロ制裁'").fetchone()[0])
    assert d["keywords"] == ["制裁", "sanctions", "Russia sanctions"]


@pytest.mark.parametrize("answer", [httpx.ConnectError("down"), httpx.ReadTimeout("slow"), "{こわれた", "[]", '"x"'])
def test_suggest_failure_keeps_input(web, cfg, answer):
    r = ollama(cfg, answer).post("/c/eu/suggest", data={"name": "対ロ制裁", "keywords": "制裁, 禁輸"})
    assert r.status_code == 200 and "エラー" in r.text
    assert field(r.text, "name") == "対ロ制裁" and field(r.text, "keywords") == "制裁, 禁輸"


def test_suggest_needs_llm_and_input(web, cfg):
    c, _ = web
    assert "英語の候補を出す" not in c.get("/c/eu").text      # LLM が未設定ならボタンを出さない
    c = ollama(cfg, ["x"])
    assert "英語の候補を出す" in c.get("/c/eu").text
    assert "日本語のキーワードを入れてください" in c.post("/c/eu/suggest", data={"name": " "}).text


def test_new_case_error_keeps_input(web):
    c, _ = web
    r = c.post("/c/eu/new", data={"name": "", "keywords": "制裁, sanctions"})
    assert "名前を入れてください" in r.text and field(r.text, "keywords") == "制裁, sanctions"


def test_edit_case_keywords(web, cfg, conn):
    c, ids = web
    en, ja = story_of(conn, ids["eu"]), story_of(conn, ids["ja"])
    c.post("/c/eu/new", data={"name": "対ロ制裁", "keywords": "制裁"})
    cid = conn.execute("SELECT id FROM cases WHERE name='対ロ制裁'").fetchone()[0]

    def states():
        return {r[0]: r[1] for r in conn.execute("SELECT story_id, state FROM case_stories WHERE case_id=?", (cid,))}
    assert set(states()) == {ja}

    r = ollama(cfg, ["sanctions"]).post(f"/c/{cid}/suggest", data={"keywords": "制裁"})
    assert field(r.text, "keywords") == "制裁, sanctions" and "<details class=\"box\" id=\"form\" open>" in r.text
    r = c.post(f"/c/{cid}/edit", data={"keywords": "制裁, sanctions", "days": 30}, follow_redirects=False)
    assert r.status_code == 303 and set(states()) == {en, ja}

    # 期間より古い記事群も、外したキーワードだけで付いていたものは外れる。承認したものは残る
    old = "2025-06-01T00:00:00+00:00"
    conn.execute("UPDATE stories SET last_published_at=? WHERE id IN (?,?)", (old, en, ja))
    conn.commit()
    c.post("/decide", data={"case_id": cid, "story_id": en, "accept": 1})
    c.post(f"/c/{cid}/edit", data={"keywords": "禁輸", "days": 1})
    assert states() == {en: "accepted"}
    assert conn.execute("SELECT last_story_at FROM cases WHERE id=?", (cid,)).fetchone()[0] == old

    # 空・テーマ・終了した事案は変えられない
    assert "1つ以上" in c.post(f"/c/{cid}/edit", data={"keywords": " "}).text
    before = conn.execute("SELECT definition FROM cases WHERE theme_key='eu'").fetchone()[0]
    c.post("/c/eu/edit", data={"keywords": "x"})
    assert conn.execute("SELECT definition FROM cases WHERE theme_key='eu'").fetchone()[0] == before
    c.post(f"/c/{cid}/close")
    assert "キーワードを変える" not in c.get(f"/c/{cid}").text
    c.post(f"/c/{cid}/edit", data={"keywords": "x"})
    assert json.loads(conn.execute("SELECT definition FROM cases WHERE id=?", (cid,)).fetchone()[0])["keywords"] == ["禁輸"]


def test_same_case_is_not_created_twice(web, conn):
    c, _ = web

    def n():
        return conn.execute("SELECT COUNT(*) FROM cases WHERE name='防空' AND level='case'").fetchone()[0]
    data = {"name": "防空", "keywords": "防空, air defence"}
    # 二度押し（ほぼ同時に2回届く）
    with ThreadPoolExecutor(4) as ex:
        res = list(ex.map(lambda _: c.post("/c/eu/new", data=data, follow_redirects=False), range(4)))
    assert n() == 1
    assert len({r.headers["location"].split("?")[0] for r in res}) == 1    # どれも同じ事案を開く
    # キーワードが違うときは、入力を残して既にあることを知らせる
    r = c.post("/c/eu/new", data={"name": "防空 ", "keywords": "迎撃"})
    assert n() == 1 and "既にあります" in r.text and field(r.text, "keywords") == "迎撃"
    # 別のテーマや、終了したあとなら同じ名前で作れる
    c.post("/c/ukraine/new", data=data)
    assert n() == 2
    c.post(res[0].headers["location"].split("?")[0] + "/close")
    c.post("/c/eu/new", data=data)
    assert n() == 3


def test_close_confirm_and_reopen(web, conn):
    c, ids = web
    c.post("/c/eu/new", data={"name": "対ロ制裁", "keywords": "sanctions"})
    cid = conn.execute("SELECT id FROM cases WHERE name='対ロ制裁'").fetchone()[0]
    en = story_of(conn, ids["eu"])

    def n():
        return conn.execute("SELECT COUNT(*) FROM case_stories WHERE case_id=?", (cid,)).fetchone()[0]
    assert "「対ロ制裁」を終えますか？" in c.get(f"/c/{cid}").text and "再開する" not in c.get(f"/c/{cid}").text
    r = c.post(f"/c/{cid}/close")
    assert "再開する" in r.text and "終えますか" not in r.text

    # 終えていた60日の間に出た記事群も、再開したときに付く
    past = (datetime.now(timezone.utc) - timedelta(days=50)).isoformat()
    conn.execute("DELETE FROM case_stories WHERE case_id=?", (cid,))
    conn.execute("UPDATE stories SET last_published_at=? WHERE id=?", (past, en))
    conn.execute("UPDATE cases SET updated_at=? WHERE id=?",
                 ((datetime.now(timezone.utc) - timedelta(days=60)).isoformat(), cid))
    conn.commit()
    assert n() == 0
    # 同じ名前の事案が動いている間は再開しない
    c.post("/c/eu/new", data={"name": "対ロ制裁", "keywords": "禁輸"})
    dup = conn.execute("SELECT MAX(id) FROM cases").fetchone()[0]
    assert "再開できません" in c.post(f"/c/{cid}/reopen").text
    c.post(f"/c/{dup}/close")
    assert "再開しました" in c.post(f"/c/{cid}/reopen").text
    assert conn.execute("SELECT state FROM cases WHERE id=?", (cid,)).fetchone()[0] == "active" and n() == 1
    # 動いている事案・テーマは再開の対象外
    assert "エラー" in c.post(f"/c/{cid}/reopen").text and "エラー" in c.post("/c/eu/reopen").text


def test_delete_case(web, conn):
    c, ids = web

    def new(name):
        c.post("/c/eu/new", data={"name": name, "keywords": "制裁"})
        return conn.execute("SELECT id FROM cases WHERE name=?", (name,)).fetchone()[0]

    def count(table, where):
        return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()[0]
    keep, cid = new("残す"), new("消す")
    html = c.get(f"/c/{cid}").text
    assert "記事群 1 件）を削除しますか" in html and "削除しますか" not in c.get("/c/eu").text
    token = field(html, "created_at")
    # 古い画面（番号が使い回された場合）とテーマは消さない
    c.post(f"/c/{cid}/delete", data={"created_at": "2020-01-01T00:00:00+00:00"})
    assert count("cases", f"id={cid}") == 1
    theme = conn.execute("SELECT created_at FROM cases WHERE theme_key='eu'").fetchone()[0]
    c.post("/c/eu/delete", data={"created_at": theme})
    assert count("cases", "theme_key='eu'") == 1
    # 消えるのは、その事案と結び付きだけ。終了した事案も消せる
    n_stories = count("stories", "1")
    c.post(f"/c/{cid}/close")
    r = c.post(f"/c/{cid}/delete", data={"created_at": token})
    assert r.status_code == 200 and "「消す」を削除しました" in r.text and r.url.path == "/c/eu"
    assert count("cases", f"id={cid}") == count("case_stories", f"case_id={cid}") == 0
    assert count("stories", "1") == n_stories and count("case_stories", f"case_id={keep}") == 1
    assert "見つかりません" in c.post(f"/c/{cid}/delete", data={"created_at": token}).text


def test_change_title(web, conn, cfg):
    c, ids = web
    aid, sid = ids["eu"], story_of(conn, ids["eu"])
    before = conn.execute("SELECT * FROM stories WHERE id=?", (sid,)).fetchone()
    links = [tuple(r) for r in conn.execute("SELECT * FROM case_stories ORDER BY case_id, story_id")]
    r = c.post(f"/a/{aid}/title", data={"title": "  手で付けた\n見出し ", "ret": f"/g/{sid}"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith(f"/g/{sid}?")
    # 記事群・記事・一覧・検索・日次まとめに出る。元の見出しも見える
    for url in (f"/g/{sid}", f"/a/{aid}"):
        t = c.get(url).text
        assert "<h1>手で付けた 見出し" in t and "元の見出し: EU agrees sanctions on Russia" in t
    assert "手で付けた 見出し" in c.get("/c/eu?days=1").text
    assert "手で付けた 見出し" in c.get("/search?q=手で付けた").text
    assert "手で付けた 見出し" in c.get("/search?q=agrees").text
    assert "手で付けた 見出し" in build_digest(conn)[1]
    # 元の見出し・照合用のキー・振り分けは変わらない
    s = conn.execute("SELECT * FROM stories WHERE id=?", (sid,)).fetchone()
    assert (s["title_key"], s["updated_at"]) == (before["title_key"], before["updated_at"])
    assert conn.execute("SELECT title FROM articles WHERE id=?", (aid,)).fetchone()[0] == "EU agrees sanctions on Russia"
    reassign(conn)
    assert [tuple(r) for r in conn.execute("SELECT * FROM case_stories ORDER BY case_id, story_id")] == links
    # 空・長すぎは変えない。見出しは文字として出す
    for bad in ("  ", "あ" * 301):
        r = c.post(f"/a/{aid}/title", data={"title": bad})
        assert "エラー" in r.text and "<h1>手で付けた 見出し" in r.text
    assert "<b>x</b>" not in c.post(f"/a/{aid}/title", data={"title": "<b>x</b>"}).text
    # 元に戻す（ボタン・元と同じ見出し）
    c.post(f"/a/{aid}/title", data={"title": "無視される", "reset": "1"})
    assert conn.execute("SELECT title, title_article_id FROM stories WHERE id=?", (sid,)).fetchone()[:] == (
        "EU agrees sanctions on Russia", None)
    c.post(f"/a/{aid}/title", data={"title": "EU agrees sanctions on Russia"})
    assert conn.execute("SELECT title_user FROM articles WHERE id=?", (aid,)).fetchone()[0] is None
    assert "エラー" in c.post("/a/99999/title", data={"title": "x", "ret": "/"}).text


def test_changed_title_survives_regroup(web, conn):
    """代表記事の入れ替わり・まとめ・分割・取り込み直しのあとも、手で付けた見出しを使う."""
    c, ids = web
    a, b = ids["ja"], ids["other"]
    sa, sb = story_of(conn, a), story_of(conn, b)

    def title(sid):
        return conn.execute("SELECT title FROM stories WHERE id=?", (sid,)).fetchone()[0]

    c.post(f"/a/{a}/title", data={"title": "手の見出し"})
    keep, drop = sorted((sa, sb))
    _merge(conn, keep, drop)
    conn.execute("UPDATE sources SET primary_src=(id=(SELECT source_id FROM articles WHERE id=?))", (b,))
    _refresh_story(conn, keep)
    conn.commit()
    assert conn.execute("SELECT lead_article_id FROM stories WHERE id=?", (keep,)).fetchone()[0] == b
    assert title(keep) == "手の見出し"
    # 代表でない記事の見出しだけを変えても記事群の見出しは変わらず、代表記事を変えると変わる
    c.post(f"/a/{a}/title", data={"reset": "1"})
    assert title(keep) == "Fukuoka prosecutors"
    c.post(f"/a/{a}/title", data={"title": "手の見出し"})
    assert title(keep) == "Fukuoka prosecutors"
    c.post(f"/a/{b}/title", data={"title": "福岡の件"})
    assert title(keep) == "福岡の件"
    new = split_article(conn, a)
    assert (title(keep), title(new)) == ("福岡の件", "手の見出し")
    insert_article(conn, url="https://bbc.com/news/fukuoka", source_id="bbc", origin="feed", title="Updated")
    _refresh_story(conn, keep)
    conn.commit()
    assert title(keep) == "福岡の件"


def test_font_size(web):
    """文字サイズは全画面に効き、Cookie に残る。元の画面（検索条件つき）に戻る."""
    c, _ = web
    r = c.get("/search?q=EU+%E5%88%B6%E8%A3%81&days=7&msg=x")
    assert "--fs:1\"" in r.text
    ret = unescape(re.search(r'name="ret" value="([^"]*)"', r.text).group(1))
    assert ret == "/search?q=EU+%E5%88%B6%E8%A3%81&days=7"   # お知らせ（msg）は引き継がない
    r = c.post("/font", data={"size": "large", "ret": ret}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == ret
    assert "max-age=" in r.headers["set-cookie"].lower()
    for path in ("/", "/review", "/add", "/feeds", "/c/eu", ret):
        text = c.get(path).text
        assert "--fs:1.2\"" in text and re.search(r'value="large" class="cur"', text)
    # 知らない値・外部の戻り先は無視する
    r = c.post("/font", data={"size": "9", "ret": "//example.com/"}, follow_redirects=False)
    assert r.headers["location"] == "/" and "set-cookie" not in r.headers
    c.cookies.delete("newsinfo_font")
    assert "--fs:1\"" in c.get("/", headers={"cookie": "newsinfo_font=bogus"}).text


def test_font_size_px_is_scaled(web):
    """px で固定した文字サイズが残っていると、そこだけ大きさが変わらない."""
    c, _ = web
    for path in ("/", "/review", "/add", "/c/eu"):
        assert not re.search(r"font(-size)?:\s*\d+px", c.get(path).text)
