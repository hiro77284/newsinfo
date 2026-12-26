"""記事の破棄と取り消し."""
import json

import pytest

pytest.importorskip("fastapi")

from newsinfo.digest import build_digest  # noqa: E402
from newsinfo.discard import discard_article, discard_story, restore_articles, restore_story  # noqa: E402
from newsinfo.llm import save_result  # noqa: E402
from newsinfo.manual import add_url  # noqa: E402
from newsinfo.runner import CollectStats, DomainThrottle, collect_feeds, fetch_bodies  # noqa: E402
from newsinfo.rawstore import RawStore  # noqa: E402
from newsinfo.stories import _merge, assign_stories, marks_of, set_mark, set_title  # noqa: E402
from newsinfo.themes import assign_cases, decide, delete_case, create_case  # noqa: E402
from newsinfo.watchlist import tag_story  # noqa: E402

from conftest import fixture, mock_client  # noqa: E402
from test_step2 import BODY_EU, art, story_of  # noqa: E402
from test_web import web  # noqa: E402,F401

JS = {"accept": "application/json"}


def links(conn, sid):
    return {r["case_id"]: r["state"] for r in conn.execute("SELECT * FROM case_stories WHERE story_id=?", (sid,))}


def check(conn):
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("SELECT COUNT(*) FROM articles WHERE story_id NOT IN (SELECT id FROM stories)").fetchone()[0] == 0


def test_discard_and_restore_story(web, conn):  # noqa: F811
    c, ids = web
    sid = story_of(conn, ids["ja"])
    uk = conn.execute("SELECT id FROM cases WHERE theme_key='ukraine'").fetchone()[0]
    set_mark(conn, sid, "star", True)
    set_title(conn, ids["ja"], "変えた見出し")
    save_result(conn, sid, "extract", "m", {"summary_ja": "要旨の文"}, None)
    decide(conn, uk, sid, accept=True)
    before = links(conn, sid)
    assert before[uk] == "accepted"

    r = c.post("/discard", data={"story_id": sid, "ret": "/c/eu?days=7"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/c/eu?days=7&msg=")
    for url in ("/", "/c/eu", "/review", "/marks", "/search?q=制裁"):
        html = c.get(url).text
        assert "変えた見出し" not in html and "対ロ制裁で合意" not in html, url
    assert "変えた見出し" not in build_digest(conn)[1]
    assert "変えた見出し" in c.get("/discarded").text
    assert "破棄した記事です" in c.get(f"/a/{ids['ja']}").text
    assert c.get(f"/g/{sid}").status_code == 404
    check(conn)

    assign_stories(conn)                                      # 記事群に戻らない
    assert story_of(conn, ids["ja"]) is None
    new = art(conn, "https://bbc.com/news/new", "まったく別の新しい記事の見出し")
    assign_stories(conn)
    assert story_of(conn, new) > sid or sid != story_of(conn, new)

    r = c.post(f"/a/{ids['ja']}/restore", follow_redirects=False)
    assert r.headers["location"].startswith(f"/g/{sid}?")     # 同じ番号で戻る
    assert links(conn, sid) == before and marks_of(conn, sid) == ["star"]
    html = c.get(f"/g/{sid}").text
    assert "変えた見出し" in html and "要旨の文" in html
    check(conn)
    assert c.post(f"/a/{ids['ja']}/restore", headers=JS).status_code == 409


def test_story_number_is_not_reused(web, conn):  # noqa: F811
    _, ids = web
    last = conn.execute("SELECT MAX(id) FROM stories").fetchone()[0]
    discard_story(conn, last)
    new = art(conn, "https://bbc.com/news/new", "まったく別の新しい記事の見出し")
    assign_stories(conn)
    assert story_of(conn, new) == last + 1


def test_discard_one_of_group(web, conn):  # noqa: F811
    c, ids = web
    copy = art(conn, "https://bbc.com/news/copy", "EU、対ロ制裁で合意（転載）", BODY_EU)
    assign_stories(conn)
    sid = story_of(conn, ids["ja"])
    assert story_of(conn, copy) == sid
    lead = conn.execute("SELECT lead_article_id FROM stories WHERE id=?", (sid,)).fetchone()[0]
    assert lead == copy                                       # 一次情報源
    save_result(conn, sid, "extract", "m", {"summary_ja": "転載の要旨"}, None)
    r = c.post(f"/a/{copy}/discard", follow_redirects=False)
    assert r.headers["location"].startswith(f"/g/{sid}?")
    s = conn.execute("SELECT * FROM stories WHERE id=?", (sid,)).fetchone()
    assert (s["n_articles"], s["lead_article_id"], s["title"]) == (1, ids["ja"], "EU、対ロ制裁で合意")
    assert "転載の要旨" not in c.get(f"/g/{sid}").text          # 代表記事が変わったので作り直す
    # 残りも破棄したあと、先に破棄したほうから戻しても、同じ記事群に戻る
    before = links(conn, sid)
    discard_article(conn, ids["ja"])
    assert conn.execute("SELECT 1 FROM stories WHERE id=?", (sid,)).fetchone() is None
    assert restore_articles(conn, [copy]) == 1 and links(conn, sid) == before
    assert restore_articles(conn, [ids["ja"]]) == 1
    assert story_of(conn, copy) == story_of(conn, ids["ja"]) == sid
    assert conn.execute("SELECT n_articles FROM stories WHERE id=?", (sid,)).fetchone()[0] == 2
    check(conn)


def test_restore_whole_group(web, conn):  # noqa: F811
    c, ids = web
    copy = art(conn, "https://bbc.com/news/copy", "EU、対ロ制裁で合意（転載）", BODY_EU)
    assign_stories(conn)
    sid = story_of(conn, ids["ja"])
    assert c.post("/discard", data={"story_id": sid}, headers=JS).json()["ok"]
    assert "一緒に破棄した 2 本を戻す" in c.get("/discarded").text
    assert c.post("/discard", data={"story_id": sid}, headers=JS).status_code == 404
    assert c.post("/restore", data={"story_id": sid}, headers=JS).json()["ok"]
    assert story_of(conn, copy) == story_of(conn, ids["ja"]) == sid
    assert c.post("/restore", data={"story_id": sid}, headers=JS).status_code == 404


def test_restore_after_merge_or_case_delete(web, conn):  # noqa: F811
    _, ids = web
    copy = art(conn, "https://bbc.com/news/copy", "EU、対ロ制裁で合意（転載）", BODY_EU)
    assign_stories(conn)
    sid, eu = story_of(conn, ids["ja"]), story_of(conn, ids["eu"])
    discard_article(conn, copy)
    _merge(conn, eu, sid)                                     # 破棄している間に記事群がまとめられた
    restore_articles(conn, [copy])
    assign_stories(conn)
    assert story_of(conn, copy) is not None
    theme = conn.execute("SELECT id FROM cases WHERE theme_key='eu'").fetchone()[0]
    case = create_case(conn, "制裁", ["Russia"], parent_id=theme)
    decide(conn, case, eu, accept=True)
    discard_story(conn, eu)
    delete_case(conn, case, conn.execute("SELECT created_at FROM cases WHERE id=?", (case,)).fetchone()[0])
    assert restore_story(conn, eu) and case not in links(conn, eu)
    check(conn)


def test_collect_does_not_bring_back(conn, cfg):
    from newsinfo.sources import load_sources, sync_sources
    sync_sources(conn, load_sources(cfg.sources_file))
    client, calls = mock_client({"https://feeds.bbci.co.uk/news/world/rss.xml": fixture("rss2.xml")})

    def collect():
        st = CollectStats()
        collect_feeds(conn, cfg, client, DomainThrottle(0), st, ["bbc"], force=True)
        return st.new_articles

    assert collect() > 0
    a = conn.execute("SELECT * FROM articles WHERE status='pending' LIMIT 1").fetchone()
    discard_article(conn, a["id"])
    assert collect() == 0
    fetch_bodies(conn, cfg, client, DomainThrottle(0), CollectStats(), RawStore(cfg.raw_dir))
    assert a["url"] not in calls                              # 本文も取りに行かない
    conn.execute("UPDATE articles SET status='headline'")
    # 同じ記事が別の URL で出てきたときも戻らない
    other = art(conn, "https://bbc.com/news/other-url", "別 URL", canonical=a["url"])
    assign_stories(conn)
    for i in (a["id"], other):
        r = conn.execute("SELECT * FROM articles WHERE id=?", (i,)).fetchone()
        assert r["story_id"] is None and r["discarded_at"]


def test_manual_add_restores(web, conn, cfg):  # noqa: F811
    _, ids = web
    sid = story_of(conn, ids["ja"])
    discard_story(conn, sid)
    aid, _ = add_url(conn, cfg, "https://example-wire.com/eu", fetch=False)
    assert aid == ids["ja"] and story_of(conn, aid) == sid


def test_llm_result_after_discard(web, conn):  # noqa: F811
    _, ids = web
    sid = story_of(conn, ids["ja"])
    discard_story(conn, sid)                                  # LLM の応答を待つ間に破棄された
    save_result(conn, sid, "extract", "m", {"summary_ja": "x"}, None)
    tag_story(conn, sid, None, "EU")
    assign_cases(conn, story_ids=[sid])
    conn.commit()
    check(conn)
    assert conn.execute("SELECT COUNT(*) FROM llm_results WHERE story_id=?", (sid,)).fetchone()[0] == 0


def test_cli(web, conn, cfg, tmp_path, capsys):  # noqa: F811
    from newsinfo.cli import main
    f = tmp_path / "config.yaml"
    f.write_text(json.dumps({"data_dir": str(cfg.data_dir), "sources_file": str(cfg.sources_file)}))
    _, ids = web
    run = lambda *a: (main(["-c", str(f), *a]), capsys.readouterr().out)  # noqa: E731
    assert run("discard", str(ids["ja"]))[0] == 0
    assert "対ロ制裁で合意" not in run("list")[1] and "対ロ制裁で合意" in run("list", "--discarded")[1]
    assert run("discard", "--undo", str(ids["ja"]))[0] == 0
    assert "対ロ制裁で合意" in run("list")[1]
    assert run("discard", "--group", "99999")[0] == 1
