"""フィードの解析: RSS 2.0 / RSS 1.0 (RDF) / Atom と、ニュースサイトマップ（Google News sitemap 形式）."""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from .util import parse_date, unescape_all


@dataclass
class FeedItem:
    url: str
    title: str | None = None
    summary: str | None = None
    published_at: str | None = None
    author: str | None = None
    lang: str | None = None


@dataclass
class SitemapIndex:
    """サイトマップのインデックス（子サイトマップの URL 一覧）."""
    urls: list[str]


class FeedParseError(ValueError):
    pass


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(el: ET.Element, name: str) -> list[ET.Element]:
    return [c for c in el if _local(c.tag) == name]


def _child(el: ET.Element, *names: str) -> ET.Element | None:
    for c in el:
        if _local(c.tag) in names:
            return c
    return None


def _text(el: ET.Element | None) -> str:
    if el is None:
        return ""
    return "".join(el.itertext()).strip()


def clean_html(s: str, limit: int = 2000) -> str:
    s = re.sub(r"<(script|style)\b.*?</\1>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = unescape_all(s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit]


def _root(content: bytes) -> ET.Element:
    try:
        return ET.fromstring(content)
    except ET.ParseError as e:
        raise FeedParseError(f"XML として読めません: {e}") from e


def parse_feed(content: bytes) -> list[FeedItem]:
    """RSS 2.0 / RDF / Atom を自動判別して記事一覧を返す."""
    root = _root(content)
    tag = _local(root.tag)
    if tag == "rss":
        ch = _child(root, "channel")
        return [_rss_item(i) for i in _children(ch, "item")] if ch is not None else []
    if tag == "RDF":
        return [_rss_item(i) for i in _children(root, "item")]
    if tag == "feed":
        return [_atom_entry(e) for e in _children(root, "entry")]
    raise FeedParseError(f"フィードの形式がわかりません（ルート要素 {tag}）")


def _rss_item(i: ET.Element) -> FeedItem:
    link = _text(_child(i, "link"))
    if not link:
        g = _child(i, "guid")
        if g is not None and g.get("isPermaLink", "true") != "false":
            link = _text(g)
    if not link:
        link = i.get("{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about", "")
    desc = _text(_child(i, "description")) or _text(_child(i, "encoded"))
    return FeedItem(
        url=link,
        title=clean_html(_text(_child(i, "title")), 500) or None,
        summary=clean_html(desc) or None,
        published_at=parse_date(_text(_child(i, "pubDate")) or _text(_child(i, "date"))),
        author=_text(_child(i, "creator")) or _text(_child(i, "author")) or None,
    )


def _atom_entry(e: ET.Element) -> FeedItem:
    link = ""
    for l in _children(e, "link"):
        if l.get("rel", "alternate") == "alternate":
            link = l.get("href", "")
            break
    au = _child(e, "author")
    return FeedItem(
        url=link,
        title=clean_html(_text(_child(e, "title")), 500) or None,
        summary=clean_html(_text(_child(e, "summary")) or _text(_child(e, "content"))) or None,
        published_at=parse_date(_text(_child(e, "published")) or _text(_child(e, "updated"))),
        author=_text(_child(au, "name")) if au is not None else None,
    )


def parse_links(content: bytes, base_url: str, link_pattern: str, date_pattern: str | None = None) -> list[FeedItem]:
    """一覧ページの HTML から、link_pattern（正規表現）に合うリンクを記事として取り出す（RSS がないサイト用）.

    date_pattern を指定すると、URL から日付（YYYYMMDD の名前付きグループ date）を取り出して公開日にする。
    """
    from urllib.parse import urljoin

    text = content.decode("utf-8", "replace")
    pat = re.compile(link_pattern)
    dpat = re.compile(date_pattern) if date_pattern else None
    seen: set[str] = set()
    items = []
    for m in re.finditer(r"<a\b[^>]*?href=[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", text, re.S | re.I):
        url = urljoin(base_url, html.unescape(m.group(1)))
        if not pat.search(url) or url in seen:
            continue
        title = clean_html(m.group(2), 500)
        if not title:
            continue
        seen.add(url)
        pub = None
        if dpat:
            dm = dpat.search(url)
            if dm:
                d = dm.group("date")
                pub = parse_date(f"{d[:4]}-{d[4:6]}-{d[6:8]}T12:00:00+09:00")
        items.append(FeedItem(url=url, title=title, published_at=pub))
    return items


def split_skipped(items: list[FeedItem], options: dict | None) -> tuple[list[FeedItem], int]:
    """フィードの skip_urls（正規表現）に当たる記事を除き、(残り, 除いた件数) を返す."""
    pats = [re.compile(p) for p in (options or {}).get("skip_urls") or []]
    kept = [i for i in items if not any(p.search(i.url) for p in pats)]
    return kept, len(items) - len(kept)


def parse_any(content: bytes, type_: str, url: str, options: dict | None = None):
    """フィードの種類に応じて解析する。sitemap のインデックスなら SitemapIndex を返す."""
    if type_ == "sitemap":
        return parse_sitemap(content)
    if type_ == "links":
        o = options or {}
        if not o.get("link_pattern"):
            raise FeedParseError("type: links には link_pattern が必要です")
        return parse_links(content, url, o["link_pattern"], o.get("date_pattern"))
    return parse_feed(content)


def parse_sitemap(content: bytes) -> list[FeedItem] | SitemapIndex:
    """ニュースサイトマップ（urlset）なら記事一覧、インデックス（sitemapindex）なら子の URL 一覧を返す."""
    root = _root(content)
    tag = _local(root.tag)
    if tag == "sitemapindex":
        return SitemapIndex([_text(_child(s, "loc")) for s in _children(root, "sitemap") if _child(s, "loc") is not None])
    if tag != "urlset":
        raise FeedParseError(f"サイトマップの形式がわかりません（ルート要素 {tag}）")
    items = []
    for u in _children(root, "url"):
        loc = _text(_child(u, "loc"))
        if not loc:
            continue
        news = _child(u, "news")
        title = pub = lang = None
        if news is not None:
            title = _text(_child(news, "title")) or None
            pub = parse_date(_text(_child(news, "publication_date")))
            p = _child(news, "publication")
            if p is not None:
                lang = _text(_child(p, "language")) or None
        if not pub:
            pub = parse_date(_text(_child(u, "lastmod")))
        items.append(FeedItem(url=loc, title=title, published_at=pub, lang=lang))
    return items
