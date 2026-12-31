from pathlib import Path

from newsinfo.manual import add_sns_post, add_url
from newsinfo.rawstore import RawStore
from newsinfo.runner import CollectStats, DomainThrottle, collect_feeds, fetch_bodies
from newsinfo.sources import load_sources, lookup_source, resolve_source, sync_sources

from conftest import fixture, mock_client

BBC_FEED = "https://feeds.bbci.co.uk/news/world/rss.xml"


def setup(conn, cfg):
    sync_sources(conn, load_sources(cfg.sources_file))


def test_sources_lookup(conn, cfg):
    setup(conn, cfg)
    assert lookup_source(conn, "https://www.bbc.co.uk/news/x") == "bbc"
    assert lookup_source(conn, "https://note.com/author-a/n/n123") == "note-a"
    assert lookup_source(conn, "https://note.com/someone/n/n9") is None
    assert resolve_source(conn, "https://news.example.co.jp/a/1") == "auto:example.co.jp"
    assert conn.execute("SELECT auto FROM sources WHERE id='auto:example.co.jp'").fetchone()[0] == 1


def test_skip_urls(conn, cfg):
    """skip_urls に当たる記事は見出しも登録しない."""
    import pytest
    text = cfg.sources_file.read_text(encoding="utf-8")
    feed = 'rss.xml", label: World}'
    cfg.sources_file.write_text(text.replace(feed, 'rss.xml", label: World, skip_urls: ["/news/videos/"]}'), encoding="utf-8")
    setup(conn, cfg)
    client, _ = mock_client({BBC_FEED: fixture("rss2.xml")})
    collect_feeds(conn, cfg, client, DomainThrottle(0), CollectStats(), source_ids=["bbc"])
    urls = [r["url"] for r in conn.execute("SELECT url FROM articles")]
    assert "https://bbc.com/news/articles/abc123" in urls
    assert not any("/news/videos/" in u for u in urls)

    cfg.sources_file.write_text(text.replace(feed, 'rss.xml", label: World, skip_urls: ["("]}'), encoding="utf-8")
    with pytest.raises(ValueError, match="skip_urls"):
        load_sources(cfg.sources_file)


def test_collect_and_bodies(conn, cfg):
    setup(conn, cfg)
    client, calls = mock_client({
        BBC_FEED: fixture("rss2.xml"),
        "https://bbc.com/news/articles/abc123": fixture("article_ja.html"),
        "https://bbc.com/news/articles/def456": (404, b""),
        "https://example-wire.com/sitemap-index.xml": fixture("sitemap_index.xml"),
        "https://example-wire.com/sitemap-news-1.xml": fixture("sitemap_news.xml"),
        "https://example-wire.com/sitemap-news-2.xml": fixture("sitemap_news.xml"),
    })
    stats = CollectStats()
    throttle = DomainThrottle(0)
    collect_feeds(conn, cfg, client, throttle, stats)
    # note-a のフィードは 404 → 失敗として記録
    assert stats.feeds_ok == 2 and stats.feeds_failed == 1
    # BBC 3件（古い1件は除外）＋ サイトマップ 1件（子2つは同じ記事）
    assert stats.new_articles == 4
    vid = conn.execute("SELECT status FROM articles WHERE url='https://bbc.com/news/videos/vid789'").fetchone()
    assert vid["status"] == "headline"   # exclude_urls に当たる動画ページは本文を取りに行かない
    assert "https://example-wire.com/sitemap-news-3.xml" not in calls   # 子サイトマップは先頭2つまで
    wire = conn.execute("SELECT * FROM articles WHERE source_id='wire'").fetchone()
    assert wire["status"] == "headline" and wire["title"] == "EU migration pact takes effect"

    fetch_bodies(conn, cfg, client, throttle, stats, RawStore(cfg.raw_dir))
    a = conn.execute("SELECT * FROM articles WHERE url='https://bbc.com/news/articles/abc123'").fetchone()
    assert a["status"] == "ok"
    assert a["credit"] == "Kyodo"
    assert a["canonical_url"] == "https://news.example.jp/articles/20261212-eu"
    v = conn.execute("SELECT * FROM article_versions WHERE article_id=?", (a["id"],)).fetchone()
    assert "制裁" in v["body"] and v["raw_path"].startswith("bbc/")
    assert "https://bbc.com/news/videos/vid789" not in calls
    d = conn.execute("SELECT * FROM articles WHERE url='https://bbc.com/news/articles/def456'").fetchone()
    assert d["status"] == "deleted"

    # 2回目: 取得間隔内なのでフィードは取りに行かない
    stats2 = CollectStats()
    collect_feeds(conn, cfg, client, throttle, stats2)
    assert stats2.feeds_skipped == 3 and stats2.new_articles == 0


def test_add_url_with_browser_html(conn, cfg):
    setup(conn, cfg)
    aid, status = add_url(conn, cfg, "https://example-wire.com/world/paywalled-1/?utm_source=x",
                          html=fixture("article_paywalled.html"))
    assert status == "partial"   # 冒頭しかない
    a = conn.execute("SELECT * FROM articles WHERE id=?", (aid,)).fetchone()
    assert a["url"] == "https://example-wire.com/world/paywalled-1"
    assert a["source_id"] == "wire" and a["credit"] == "Reuters" and a["origin"] == "browser"
    # 全文を送り直すと新しい版になる
    aid2, status2 = add_url(conn, cfg, "https://example-wire.com/world/paywalled-1", html=fixture("article_ja.html"))
    assert aid2 == aid and status2 == "ok"
    n = conn.execute("SELECT COUNT(*) FROM article_versions WHERE article_id=?", (aid,)).fetchone()[0]
    assert n == 2


def test_add_url_fetch(conn, cfg):
    setup(conn, cfg)
    client, _ = mock_client({"https://blog.example.org/post/1": fixture("article_ja.html")})
    aid, status = add_url(conn, cfg, "https://blog.example.org/post/1", client=client)
    assert status == "ok"
    assert conn.execute("SELECT source_id FROM articles WHERE id=?", (aid,)).fetchone()[0] == "auto:example.org"


def test_sns_post(conn, cfg, tmp_path: Path):
    setup(conn, cfg)
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG fake")
    aid, new = add_sns_post(conn, cfg, platform="x", author_name="経済産業省", handle="@meti_NIPPON",
                            body="本日、半導体戦略を改定しました。\n詳細はリンク先へ。", posted_at="2026-12-13T08:30+09:00",
                            image=img)
    assert new
    a = conn.execute("SELECT * FROM articles WHERE id=?", (aid,)).fetchone()
    assert a["kind"] == "sns_post" and a["source_id"] == "sns:x:meti_NIPPON"
    assert a["published_at"] == "2026-12-12T23:30:00+00:00"
    sp = conn.execute("SELECT * FROM sns_posts WHERE article_id=?", (aid,)).fetchone()
    assert (cfg.data_dir / sp["image_path"]).exists()
    # 同じ本文をもう一度貼っても1件のまま
    aid2, new2 = add_sns_post(conn, cfg, platform="x", author_name="経済産業省", handle="@meti_NIPPON",
                              body="本日、半導体戦略を改定しました。\n詳細はリンク先へ。")
    assert aid2 == aid and not new2


def test_sources_yaml_example_loads():
    defs = load_sources(Path(__file__).parent.parent / "config" / "sources.example.yaml")
    ids = {d.id for d in defs}
    assert {"nhk", "bbc", "reuters", "kantei", "meti", "nikkei-xtech", "note-tag-powerpoint"} <= ids
    reuters = next(d for d in defs if d.id == "reuters")
    assert reuters.fetch_body is False and reuters.feeds[0].type == "sitemap"
    meti = next(d for d in defs if d.id == "meti")
    links = [f for f in meti.feeds if f.type == "links"][0]
    assert not links.enabled and "link_pattern" in links.options
    assert not [f for f in meti.feeds if f.type == "rss"][0].enabled


def test_exclude_applies_to_already_pending(conn, cfg):
    """台帳に exclude_urls を足す前に登録された記事も、本文取得の時点で見出しだけにする."""
    setup(conn, cfg)
    from newsinfo.store import insert_article
    aid, _ = insert_article(conn, url="https://bbc.com/news/videos/old1", source_id="bbc", origin="feed")
    client, calls = mock_client({})
    stats = CollectStats()
    fetch_bodies(conn, cfg, client, DomainThrottle(0), stats, RawStore(cfg.raw_dir))
    assert calls == []
    assert conn.execute("SELECT status FROM articles WHERE id=?", (aid,)).fetchone()[0] == "headline"


def test_migrate_adds_exclude_column(tmp_path):
    import sqlite3
    from newsinfo.db import connect
    p = tmp_path / "old.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE sources (id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'unknown', "
              "lang TEXT, primary_src INTEGER NOT NULL DEFAULT 0, reliability TEXT, paywall TEXT NOT NULL DEFAULT 'none', "
              "fetch_body INTEGER NOT NULL DEFAULT 1, interval_min INTEGER NOT NULL DEFAULT 60, notes TEXT, "
              "auto INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, "
              "updated_at TEXT NOT NULL)")
    c.commit(); c.close()
    conn = connect(p)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(sources)")}
    assert "exclude_urls" in cols


YAHOO = "https://news.yahoo.co.jp"


def _yahoo_yaml(prefix: str = "") -> str:
    return "sources:\n" + "".join(f"""
  - id: yahoo-{a}
    kind: blog
    {prefix if a == 'a' else ''}
    fetch: {{body: false}}
    feeds:
      - {{url: "{YAHOO}/users/expert/{a}", type: links, label: {a}, link_pattern: '/expert/articles/[0-9A-Za-z]+$'}}
""" for a in ("a", "b"))


def test_authors_without_url_prefix(conn, cfg):
    """記事の URL に著者名が入らないサイトでも、フィードごとに著者を分ける."""
    # 以前に url_prefixes を書いていた場合も、台帳から消せば効かなくなる
    cfg.sources_file.write_text(_yahoo_yaml("url_prefixes: [news.yahoo.co.jp/expert/articles]"), encoding="utf-8")
    setup(conn, cfg)
    assert lookup_source(conn, f"{YAHOO}/expert/articles/zz") == "yahoo-a"
    cfg.sources_file.write_text(_yahoo_yaml(), encoding="utf-8")
    setup(conn, cfg)
    assert lookup_source(conn, f"{YAHOO}/expert/articles/zz") is None

    # 先に手動で送った記事（未分類の情報源 auto:yahoo.co.jp になる）。b1 はあとで b のページでも見つかる
    for u in (f"{YAHOO}/expert/articles/b1", f"{YAHOO}/expert/articles/c1"):
        add_url(conn, cfg, u, fetch=False)
    client, _ = mock_client({
        f"{YAHOO}/users/expert/a": b'<a href="/expert/articles/a1">A one</a>',
        f"{YAHOO}/users/expert/b": b'<a href="/expert/articles/b1">B one</a><a href="/expert/articles/b2">B two</a>',
    })
    collect_feeds(conn, cfg, client, DomainThrottle(0), CollectStats())
    got = {r["url"].rsplit("/", 1)[-1]: r["source_id"] for r in conn.execute("SELECT url, source_id FROM articles")}
    assert got == {"a1": "yahoo-a", "b1": "yahoo-b", "b2": "yahoo-b", "c1": "auto:yahoo.co.jp"}


def test_theme_feed_covers_manual_article(conn, cfg, tmp_path):
    """先に手動で送って振り分け済みの記事も、フィードで見つかればテーマの feeds: で付く."""
    from newsinfo.stories import assign_stories
    from newsinfo.themes import assign_cases, load_themes, sync_themes

    cfg.sources_file.write_text(_yahoo_yaml(), encoding="utf-8")
    setup(conn, cfg)
    th = tmp_path / "themes.yaml"
    th.write_text('themes:\n  - {id: defense, name: 安全保障・軍事, feeds: ["yahoo-a:a"], categories: [安全保障・軍事]}\n',
                  encoding="utf-8")
    sync_themes(conn, load_themes(th))

    def run():
        assign_stories(conn)
        assign_cases(conn)
        return {r["url"].rsplit("/", 1)[-1] for r in conn.execute(
            """SELECT a.url FROM articles a JOIN case_stories cs ON cs.story_id=a.story_id WHERE cs.state='auto'""")}

    aid, _ = add_url(conn, cfg, f"{YAHOO}/expert/articles/a1", fetch=False)
    conn.execute("UPDATE articles SET title='戦車の話', status='ok' WHERE id=?", (aid,))
    assert run() == set()
    client, _ = mock_client({
        f"{YAHOO}/users/expert/a": '<a href="/expert/articles/a1">戦車の話</a><a href="/expert/articles/a2">無人機と防空</a>'.encode(),
        f"{YAHOO}/users/expert/b": '<a href="/expert/articles/b1">料理のこつ</a>'.encode(),
    })
    collect_feeds(conn, cfg, client, DomainThrottle(0), CollectStats())
    assert run() == {"a1", "a2"}
