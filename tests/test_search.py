"""検索: 記事番号・情報源・URL."""
import re
from html import unescape
from urllib.parse import urlencode

import pytest

pytest.importorskip("fastapi")

from newsinfo.discard import discard_article  # noqa: E402
from newsinfo.search import parse_ids  # noqa: E402

from test_step2 import story_of  # noqa: E402
from test_web import web  # noqa: E402,F401


def find(c, q, **kw):
    """(見つかった記事群の id, 画面の HTML)."""
    r = c.get("/search?" + urlencode({"q": q, **kw}))
    assert r.status_code == 200
    return {int(x) for x in re.findall(r'name="story_id" value="(\d+)" form="bulk"', r.text)}, unescape(r.text)


def make_old(conn, sid):
    conn.execute("UPDATE stories SET first_published_at='2025-02-01', last_published_at='2025-02-01' WHERE id=?", (sid,))
    conn.commit()


def test_parse_ids():
    assert parse_ids("12") == [12]
    assert parse_ids("記事 12, 13　12、14") == [12, 13, 14]
    assert parse_ids("12 EU") == parse_ids("") == parse_ids("-1") == parse_ids("9" * 19) == []


def test_by_id(web, conn):  # noqa: F811
    c, ids = web
    s = {k: story_of(conn, v) for k, v in ids.items()}
    make_old(conn, s["other"])
    assert find(c, ids["other"], by="id", days=1)[0] == {s["other"]}        # 期間を問わない
    assert find(c, f"{ids['eu']} {ids['other']}", by="id")[0] == {s["eu"], s["other"]}
    assert "数字で入れて" in find(c, "EU", by="id")[1]
    assert find(c, "9" * 30, by="id")[0] == set()
    # 既定は語として探し、番号としての候補はリンクで出すだけ（一括分類に混ざらない）
    found, html = find(c, ids["other"])
    assert found == set() and f'/search?q={ids["other"]}&days=30&by=id' in html


def test_by_source(web, conn):  # noqa: F811
    c, ids = web
    s = {k: story_of(conn, v) for k, v in ids.items()}
    found, html = find(c, "bbc", by="source")
    assert found == {s["eu"], s["other"]} and "BBC News（bbc）" in html
    assert find(c, "Example", by="source")[0] == {s["ja"]}                  # 名前の一部
    assert "当てはまる情報源がありません" in find(c, "nothing", by="source")[1]
    make_old(conn, s["other"])
    assert find(c, "BBC", by="source")[0] == {s["eu"]}                      # 期間で絞る
    assert "/search?q=bbc&days=30&by=source" in find(c, "bbc")[1]
    assert "/search?q=bbc&by=source" in unescape(c.get("/feeds").text)


def test_by_url(web, conn):  # noqa: F811
    c, ids = web
    s = {k: story_of(conn, v) for k, v in ids.items()}
    # 貼っただけで URL として探す。www・http・追跡用の引数・# の違いは無視する
    for u in ("https://bbc.com/news/fukuoka", "http://www.bbc.com/news/fukuoka/?utm_source=x#top"):
        found, html = find(c, u)
        assert found == {s["other"]} and '<option value="url" selected>' in html
    assert find(c, "bbc.com/news/fukuoka", by="url")[0] == {s["other"]}
    assert find(c, "https://bbc.com/news/")[0] == {s["eu"], s["other"]}     # 一部
    assert find(c, "news/fuku", by="url")[0] == {s["other"]}
    assert find(c, "bbc_com/news", by="url")[0] == set()                    # _ は任意の1文字ではない
    assert find(c, "http://[")[0] == set()
    conn.execute("UPDATE articles SET canonical_url='https://bbc.com/x/1' WHERE id=?", (ids["other"],))
    conn.commit()
    make_old(conn, s["other"])
    assert find(c, "https://bbc.com/x/1", days=1)[0] == {s["other"]}        # 正規 URL、期間を問わない
    assert find(c, "https://bbc.com/news/")[0] == {s["eu"]}                 # 一部のときは期間で絞る


def test_discarded(web, conn):  # noqa: F811
    c, ids = web
    discard_article(conn, ids["other"])
    for q, by in ((ids["other"], "id"), ("https://bbc.com/news/fukuoka", "")):
        found, html = find(c, q, by=by)
        assert found == set() and f'href="/a/{ids["other"]}"' in html and "破棄した記事）" in html


def test_ret_keeps_kind(web):  # noqa: F811
    c, _ = web
    assert "/search?q=bbc&days=7&by=source" in find(c, "bbc", by="source", days=7)[1]
    assert '<option value="title" selected>' in find(c, "EU", title=1)[1]   # 前の URL
    assert find(c, "EU", by="zzz")[0]
