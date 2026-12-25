"""Chrome 拡張の受け口（/api/cases・/api/capture）."""
import httpx
import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from newsinfo.llm import save_result  # noqa: E402
from newsinfo.manual import add_sns_post  # noqa: E402
from newsinfo.web import MAX_CAPTURE_BYTES, create_app  # noqa: E402

from conftest import fixture  # noqa: E402
from test_step2 import art, story_of  # noqa: E402
from test_web import web  # noqa: E402,F401

AUTH = {"Authorization": "Bearer secret-token", "Origin": "chrome-extension://abcdefg"}
FULL = fixture("article_ja.html").decode()
SHORT = fixture("article_paywalled.html").decode()
URL = "https://example-wire.com/world/sanctions"


@pytest.fixture
def api(web, cfg, monkeypatch):  # noqa: F811
    """テーマ（EU・ウクライナ）の入った DB の上で、画面のパスワードとトークンの両方を設定した Web 画面."""
    monkeypatch.setenv("NEWSINFO_WEB_PASSWORD", "pw")
    monkeypatch.setenv("NEWSINFO_CAPTURE_TOKEN", "secret-token")
    fetched = []

    def handler(req):
        fetched.append(str(req.url))
        return httpx.Response(200, content=FULL.encode()) if "ok" in str(req.url) else httpx.Response(403)
    c = TestClient(create_app(cfg, fetch_transport=httpx.MockTransport(handler)), headers=AUTH)
    c.fetched = fetched
    return c


def article(conn, aid):
    return conn.execute("SELECT * FROM articles WHERE id=?", (aid,)).fetchone()


def versions(conn, aid):
    return [r["body"] for r in conn.execute("SELECT body FROM article_versions WHERE article_id=? ORDER BY id", (aid,))]


def test_token(api, cfg, monkeypatch):
    assert api.get("/api/cases").status_code == 200
    for bad in ({"Authorization": "Bearer x"}, {"Authorization": "Bearer トークン".encode()}, {"Authorization": ""}):
        assert api.get("/api/cases", headers=bad).status_code == 401
    assert api.post("/api/capture", json={"url": URL}, headers={"Authorization": "Basic OnB3"}).status_code == 401
    # トークンで開けるのは /api/ だけ。画面は今までどおりパスワードが要る
    assert api.get("/").status_code == 401
    # トークンが未設定なら受け付けない（空のトークンでも通らない）
    monkeypatch.setenv("NEWSINFO_CAPTURE_TOKEN", " ")
    c = TestClient(create_app(cfg))
    assert c.get("/api/cases", headers={"Authorization": "Bearer "}).status_code == 503


def test_rejects_bad_input(api, conn):
    n = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    for u in ("chrome://extensions", "file:///etc/passwd", "javascript:alert(1)", "https://", ""):
        assert api.post("/api/capture", json={"url": u, "html": FULL}).status_code == 400
    assert api.post("/api/capture", content=b"{}", headers={"Content-Length": str(MAX_CAPTURE_BYTES + 1)}).status_code == 413
    assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == n


def test_full_text_fills_headline_article(api, conn):
    """フィードで見出しだけ入っていた購読記事に、全文を送る."""
    aid = art(conn, URL, "首脳会議が閉幕", source="wire")
    from newsinfo.web import reassign
    reassign(conn)
    sid = story_of(conn, aid)
    save_result(conn, sid, "extract", "m", {"summary_ja": "見出しだけの要旨"}, None)
    conn.commit()
    assert not conn.execute("SELECT 1 FROM case_stories WHERE story_id=?", (sid,)).fetchone()

    r = api.post("/api/capture", json={"url": URL + "?utm_source=x#top", "title": "t", "html": FULL}).json()
    assert r["article_id"] == aid and r["path"] == f"/g/{sid}"
    assert (r["new"], r["saved"], r["status"]) == (False, True, "ok") and r["chars"] > 400
    assert "EU" in r["cases"]                                          # 本文で振り分け直される
    assert article(conn, aid)["title"] == "首脳会議が閉幕"               # 見出しは変えない
    assert conn.execute("SELECT origin FROM article_versions WHERE article_id=?", (aid,)).fetchone()[0] == "browser"
    assert not conn.execute("SELECT 1 FROM llm_results WHERE story_id=?", (sid,)).fetchone()   # 要旨は作り直す

    # 同じものをもう一度送っても増えない。作り直した要旨も消さない
    save_result(conn, sid, "extract", "m", {"summary_ja": "全文の要旨"}, None)
    conn.commit()
    assert api.post("/api/capture", json={"url": URL, "html": FULL}).json()["saved"]
    assert len(versions(conn, aid)) == 1
    assert conn.execute("SELECT 1 FROM llm_results WHERE story_id=?", (sid,)).fetchone()


def test_worse_page_does_not_replace_full_text(api, conn):
    aid = api.post("/api/capture", json={"url": URL, "html": FULL}).json()["article_id"]
    before = versions(conn, aid)
    for html in (SHORT, "<html><body></body></html>"):   # ログイン切れ・本文なし
        r = api.post("/api/capture", json={"url": URL, "html": html}).json()
        assert (r["saved"], r["status"]) == (False, "ok") and versions(conn, aid) == before


def test_declared_charset_is_ignored(api, conn):
    html = FULL.replace('charset="utf-8"', 'charset="shift_jis"')
    assert html != FULL
    r = api.post("/api/capture", json={"url": URL, "html": html}).json()
    assert r["status"] == "ok" and "欧州連合" in versions(conn, r["article_id"])[0]
    assert "EU、新たな対ロ制裁で合意" in article(conn, r["article_id"])["title"]


def test_page_without_body(api, conn):
    r = api.post("/api/capture", json={"url": URL, "title": " 動画 ", "html": "<html></html>"}).json()
    assert (r["new"], r["saved"], r["status"], r["chars"]) == (True, False, "headline", 0)
    assert article(conn, r["article_id"])["title"] == "動画" and r["path"].startswith("/g/")


def test_url_only(api, conn):
    # 本文を取りに行く情報源は、その場で取得する
    r = api.post("/api/capture", json={"url": "https://blog.example.org/ok", "title": "t"}).json()
    assert (r["new"], r["status"]) == (True, "ok") and "EU" in r["cases"]
    # 取得できなくても、見出し付きで登録は残る
    r = api.post("/api/capture", json={"url": "https://blog.example.org/ng", "title": "会員限定の記事"}).json()
    assert r["status"] == "failed" and article(conn, r["article_id"])["title"] == "会員限定の記事"
    # 台帳で本文を取りに行かない情報源と、本文のある記事は取りに行かない
    api.fetched.clear()
    r = api.post("/api/capture", json={"url": URL, "title": "t"}).json()
    assert r["status"] == "headline"
    api.post("/api/capture", json={"url": URL, "html": FULL})
    r = api.post("/api/capture", json={"url": URL}).json()
    assert (r["new"], r["status"]) == (False, "ok") and api.fetched == []


def test_choose_cases(api, web, conn):  # noqa: F811
    ids = {c["name"]: c["id"] for c in api.get("/api/cases").json()["cases"]}
    assert set(ids) == {"EU", "ウクライナ"}
    page = {"url": "https://blog.example.org/cooking", "html": FULL.replace("EU", "X").replace("欧州連合", "Y")}
    r = api.post("/api/capture", json={**page, "case_ids": [ids["ウクライナ"], ids["ウクライナ"], 9999]}).json()
    assert r["cases"] == ["ウクライナ"] and r["missing_cases"] == 1
    st = conn.execute("SELECT state FROM case_stories WHERE case_id=? AND story_id=?",
                      (ids["ウクライナ"], story_of(conn, r["article_id"]))).fetchone()
    assert st["state"] == "accepted"
    # 終えた事案は一覧に出ない
    conn.execute("INSERT INTO cases (level, name, parent_id, definition, state, created_at, updated_at) "
                 "VALUES ('case', '終了', ?, '{}', 'closed', '', '')", (ids["EU"],))
    conn.commit()
    assert "終了" not in api.get("/api/cases").text


def test_pasted_post_is_kept(api, conn, cfg):
    aid, _ = add_sns_post(conn, cfg, platform="x", author_name="a", body="貼り付けた投稿", url="https://x.com/a/status/1")
    r = api.post("/api/capture", json={"url": "https://x.com/a/status/1", "html": FULL}).json()
    assert r["article_id"] == aid and not r["saved"] and versions(conn, aid) == ["貼り付けた投稿"]


POST = {"platform": "x", "author": "経済産業省", "handle": "@meti_NIPPON", "body": "EU（欧州連合）との協議について。",
        "url": "https://x.com/meti_NIPPON/status/1", "posted_at": "2026-12-20T01:02:03.000Z"}


def test_sns_post(api, conn):
    ids = {c["name"]: c["id"] for c in api.get("/api/cases").json()["cases"]}
    r = api.post("/api/post", json={**POST, "case_ids": [ids["ウクライナ"]]}).json()
    assert r["new"] and set(r["cases"]) == {"EU", "ウクライナ"} and r["path"].startswith("/g/")
    a = article(conn, r["article_id"])
    assert (a["kind"], a["source_id"], a["status"]) == ("sns_post", "sns:x:meti_NIPPON", "ok")
    assert a["published_at"] == "2026-12-20T01:02:03+00:00"
    # 同じ投稿を送り直すと、増えずに本文の新しい版になる
    r2 = api.post("/api/post", json={**POST, "body": "EU（欧州連合）との協議について。（全文）"}).json()
    assert (r2["article_id"], r2["new"]) == (r["article_id"], False) and len(versions(conn, r["article_id"])) == 2
    # URL・日時・アカウントは省ける
    r = api.post("/api/post", json={"platform": "facebook", "author": "A", "body": "b", "url": "", "posted_at": ""}).json()
    assert r["new"]


def test_sns_post_bad_input(api):
    for bad in ({"author": " "}, {"body": ""}, {"platform": "mixi"}, {"url": "javascript:alert(1)"}, {"posted_at": "昨日"}):
        r = api.post("/api/post", json={**POST, **bad})
        assert r.status_code == 400 and r.json()["error"]
    assert api.post("/api/post", json=POST, headers={"Authorization": "Bearer x"}).status_code == 401


def test_sns_post_replaces_captured_page(api, conn):
    """投稿のページを先に記事として保存していたら、投稿として直す."""
    first = api.post("/api/capture", json={"url": POST["url"], "title": "X", "html": FULL}).json()
    r = api.post("/api/post", json=POST).json()
    a = article(conn, first["article_id"])
    assert r["article_id"] == a["id"] and not r["new"]
    assert (a["kind"], a["source_id"], a["author"], a["title"]) == ("sns_post", "sns:x:meti_NIPPON", "経済産業省", POST["body"])
    assert versions(conn, a["id"])[-1] == POST["body"]
    title = conn.execute("SELECT title FROM stories WHERE id=?", (a["story_id"],)).fetchone()[0]
    assert title == POST["body"]


def test_heading(api, conn):
    """クリップボードの見出し: 新しい記事にも登録済みの記事にも付き、元の見出しは残る."""
    def story_title(r):
        return conn.execute("SELECT title FROM stories WHERE id=?", (int(r["path"].split("/")[-1]),)).fetchone()[0]

    r = api.post("/api/capture", json={"url": URL, "html": FULL, "heading": " コピーした\n見出し "}).json()
    a = article(conn, r["article_id"])
    assert r["heading"] == a["title_user"] == story_title(r) == "コピーした 見出し"
    assert "EU、新たな対ロ制裁で合意" in a["title"]
    # 見出しなしで送り直しても消えず、別の見出しなら付け替わる
    r = api.post("/api/capture", json={"url": URL, "html": FULL, "heading": " "}).json()
    assert r["heading"] is None and story_title(r) == "コピーした 見出し"
    r = api.post("/api/capture", json={"url": URL, "heading": "別の見出し"}).json()
    assert story_title(r) == "別の見出し"
    # 長すぎる見出しは、記事を保存する前に断る
    n = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    assert api.post("/api/capture", json={"url": URL + "/2", "html": FULL, "heading": "あ" * 301}).status_code == 400
    assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == n
