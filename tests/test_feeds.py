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


def test_registrable_domain():
    assert registrable_domain("news.bbc.co.uk") == "bbc.co.uk"
    assert registrable_domain("www3.nhk.or.jp") == "nhk.or.jp"
    assert registrable_domain("jp.reuters.com") == "reuters.com"
