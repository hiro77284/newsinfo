"""検索結果の一括分類: まとめて付ける・外す、取り消し、見出しだけの検索."""
import re
from html import unescape
from urllib.parse import parse_qs, urlparse

import pytest

pytest.importorskip("fastapi")

from newsinfo.discard import discard_story  # noqa: E402
from newsinfo.themes import decide  # noqa: E402

from test_step2 import story_of  # noqa: E402
from test_web import web  # noqa: E402,F401

RET = "/search?q=a&days=7&title=1"


@pytest.fixture
def env(web, conn):  # noqa: F811
    c, ids = web
    case = {r["theme_key"]: r["id"] for r in conn.execute("SELECT id, theme_key FROM cases")}
    return c, case, {k: story_of(conn, v) for k, v in ids.items()}


def states(conn, case_id):
    return {r["story_id"]: r["state"] for r in
            conn.execute("SELECT story_id, state FROM case_stories WHERE case_id=?", (case_id,))}


def bulk(c, case_id, sids, accept):
    r = c.post("/bulk", data={"case_id": case_id, "story_id": sids, "accept": accept, "ret": RET}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith(RET)
    q = parse_qs(urlparse(r.headers["location"]).query)
    return q["msg"][0], q.get("undo", [None])[0]


def undo(c, key):
    r = c.post("/bulk/undo", data={"undo": key, "ret": RET}, follow_redirects=False)
    return parse_qs(urlparse(r.headers["location"]).query)["msg"][0]


def test_attach_and_undo(env, conn):
    c, case, s = env
    uk = case["ukraine"]
    before = states(conn, uk)
    assert before == {s["eu"]: "pending", s["ja"]: "pending"}
    last = conn.execute("SELECT last_story_at FROM cases WHERE id=?", (uk,)).fetchone()[0]
    sids = list(set(s.values()))
    msg, key = bulk(c, uk, sids, 1)
    assert msg.startswith(f"{len(sids)} 件を「ウクライナ」に付けました")
    assert states(conn, uk) == dict.fromkeys(sids, "accepted")
    assert conn.execute("SELECT last_story_at FROM cases WHERE id=?", (uk,)).fetchone()[0]
    page = c.get(f"{RET}&undo={key}").text
    assert "いまの一括操作を取り消す" in page
    # 同じ操作をもう一度しても変わらず、取り消しも出ない
    msg, again = bulk(c, uk, sids, 1)
    assert msg.startswith("0 件") and f"{len(sids)} 件はすでに承認済み" in msg and again is None
    # 取り消すと、確認待ちだったものは確認待ちに、付いていなかったものは付いていない状態に戻る
    assert undo(c, key) == f"{len(sids)} 件を元の状態に戻しました"
    assert states(conn, uk) == before
    assert conn.execute("SELECT last_story_at FROM cases WHERE id=?", (uk,)).fetchone()[0] == last
    assert undo(c, key).startswith("エラー")
    assert "いまの一括操作を取り消す" not in c.get(f"{RET}&undo={key}").text


def test_detach(env, conn):
    c, case, s = env
    before = states(conn, case["eu"])
    assert before[s["eu"]] == "auto" and s["other"] not in before
    msg, key = bulk(c, case["eu"], [s["eu"], s["other"]], 0)
    assert msg == "1 件を「EU」から外しました。1 件はもともと付いていません"
    after = states(conn, case["eu"])
    assert after[s["eu"]] == "rejected" and s["other"] not in after
    # 一括操作のあとで決め直したものは、取り消しても変えない
    decide(conn, case["eu"], s["eu"], accept=True)
    assert "1 件は、そのあと変わった" in undo(c, key)
    assert states(conn, case["eu"])[s["eu"]] == "accepted"


def test_errors(env, conn):
    c, case, s = env
    before = states(conn, case["eu"])
    assert bulk(c, case["eu"], [], 1)[0] == "エラー: 記事を選んでください"
    assert bulk(c, "", [s["other"]], 1)[0] == "エラー: テーマ・事案を選んでください"
    conn.execute("UPDATE cases SET enabled=0 WHERE id=?", (case["ukraine"],))
    conn.commit()
    assert bulk(c, case["ukraine"], [s["other"]], 1)[0].startswith("エラー: テーマ・事案が見つかりません")
    discard_story(conn, s["other"])            # 検索したあとに破棄された記事群
    msg, key = bulk(c, case["eu"], [s["other"]], 1)
    assert "1 件は破棄か統合されていて" in msg and key is None
    assert states(conn, case["eu"]) == before
    r = c.post("/bulk", data={"case_id": case["eu"], "story_id": [s["eu"]], "accept": 1, "ret": "//evil.example/"},
               follow_redirects=False)
    assert r.headers["location"].startswith("/search?")


def test_search_page(env, conn):
    c, case, s = env
    conn.execute("UPDATE articles SET summary='説明文だけの語' WHERE story_id=?", (s["other"],))
    conn.commit()
    html = unescape(c.get("/search?q=説明文だけの語").text)
    assert re.search(rf'<input type="checkbox" name="story_id" value="{s["other"]}" form="bulk"', html)
    assert f'<option value="{case["eu"]}">EU</option>' in html
    html = c.get("/search?q=説明文だけの語&title=1").text
    assert 'name="story_id"' not in html and 'id="bulk"' not in html
    html = c.get("/search?q=制裁&title=1").text
    assert '<span class="tag auto">EU</span>' in html and "ウクライナ（確認待ち）" in html
    # 検索以外の一覧にはチェックを出さない
    assert 'type="checkbox"' not in c.get("/c/eu").text
