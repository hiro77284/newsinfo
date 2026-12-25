from newsinfo.feeds import SitemapIndex, parse_feed, parse_sitemap
from newsinfo.urls import canon_url, registrable_domain

from conftest import fixture


def test_rss2():
    items = parse_feed(fixture("rss2.xml"))
    assert len(items) == 4
    assert items[0].title == "EU leaders agree new sanctions package"
    assert items[0].summary == "The package targets energy exports."
    assert items[0].published_at == "2026-12-12T10:00:00+00:00"


def test_atom():
    [it] = parse_feed(fixture("atom.xml"))
    assert it.url.endswith("20261212001.html")
    assert it.published_at == "2026-12-12T06:00:00+00:00"
    assert it.author == "商務情報政策局"


def test_rdf():
    [it] = parse_feed(fixture("rdf.xml"))
    assert it.title == "大手企業でランサムウエア被害"
    assert it.published_at == "2026-12-12T00:00:00+00:00"


def test_sitemap():
    idx = parse_sitemap(fixture("sitemap_index.xml"))
    assert isinstance(idx, SitemapIndex) and len(idx.urls) == 3
    [it] = parse_sitemap(fixture("sitemap_news.xml"))
    assert it.title == "EU migration pact takes effect"
    assert it.lang == "en"


def test_canon_url():
    assert canon_url("https://www.bbc.com/news/articles/abc123?at_medium=RSS&at_campaign=rss#x") == \
        "https://bbc.com/news/articles/abc123"
    assert canon_url("https://example.com/a/?id=3&utm_source=x") == "https://example.com/a?id=3"
    # Al Jazeera の RSS のリンクに付く引数
    assert canon_url("https://www.aljazeera.com/news/2026/12/25/abc?traffic_source=rss") == \
        "https://aljazeera.com/news/2026/12/25/abc"


def test_registrable_domain():
    assert registrable_domain("news.bbc.co.uk") == "bbc.co.uk"
    assert registrable_domain("www3.nhk.or.jp") == "nhk.or.jp"
    assert registrable_domain("jp.reuters.com") == "reuters.com"


def test_links():
    from newsinfo.feeds import parse_links
    items = parse_links(fixture("meti_press.html"), "https://www.meti.go.jp/press/index.html",
                        r"/press/\d{4}/\d{2}/\d{11}/\d{11}\.html$", r"/(?P<date>\d{8})\d{3}/")
    # 重複・パターン外・文字のないリンクは除く。相対 URL は一覧ページ基準で解決する
    assert [i.url for i in items] == [
        "https://www.meti.go.jp/press/2026/12/20261219002/20261219002.html",
        "https://www.meti.go.jp/press/2026/12/20261218001/20261218001.html",
    ]
    assert items[0].title == "半導体・デジタル産業戦略を改定しました"
    assert items[0].published_at == "2026-12-19T03:00:00+00:00"


def test_naive_date_is_japan_time():
    from newsinfo.util import parse_date
    assert parse_date("2026-12-21T17:40:00") == "2026-12-21T08:40:00+00:00"
    assert parse_date("Sat, 12 Dec 2026 10:00:00 GMT") == "2026-12-12T10:00:00+00:00"
