"""記事ページからの本文抽出（trafilatura）と、配信元クレジットの検出."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

log = logging.getLogger(__name__)

# 日本語: 「（共同）」「（時事）」など。英語: 「LONDON, Dec 12 (Reuters) -」など
CREDIT_JA = re.compile(r"[（(](共同|時事|ロイター|AFP|AP|ブルームバーグ|Bloomberg|新華社|聯合|ＡＦＰ|ＡＰ)(?:＝[^）)]{0,20})?[）)]")
CREDIT_EN = re.compile(r"\((Reuters|AP|AFP|Bloomberg|Kyodo|Jiji|Xinhua|Yonhap)\)")
CREDIT_NAMES = {"ロイター": "Reuters", "ＡＦＰ": "AFP", "ＡＰ": "AP", "ブルームバーグ": "Bloomberg",
                "共同": "Kyodo", "時事": "Jiji", "新華社": "Xinhua", "聯合": "Yonhap"}
CANONICAL = re.compile(r"<link[^>]+rel=[\"']canonical[\"'][^>]*>", re.I)
HREF = re.compile(r"href=[\"']([^\"']+)[\"']", re.I)


@dataclass
class Extracted:
    title: str | None
    body: str
    author: str | None
    published_at: str | None
    lang: str | None
    canonical_url: str | None
    credit: str | None


def detect_credit(text: str) -> str | None:
    """本文冒頭の配信元クレジットを返す（共同 → Kyodo のように英語名に寄せる）."""
    head = text[:600]
    m = CREDIT_JA.search(head) or CREDIT_EN.search(head)
    if not m:
        return None
    return CREDIT_NAMES.get(m.group(1), m.group(1))


def find_canonical(html_text: str) -> str | None:
    m = CANONICAL.search(html_text[:200_000])
    if m:
        h = HREF.search(m.group(0))
        if h:
            return h.group(1)
    return None


def decode_html(content: bytes, content_type: str | None = None) -> str:
    enc = None
    if content_type and "charset=" in content_type.lower():
        enc = content_type.lower().split("charset=")[-1].split(";")[0].strip()
    if not enc:
        m = re.search(rb"<meta[^>]+charset=[\"']?([A-Za-z0-9_\-]+)", content[:4096], re.I)
        if m:
            enc = m.group(1).decode("ascii", "ignore")
    for e in (enc, "utf-8", "cp932", "euc-jp"):
        if not e:
            continue
        try:
            return content.decode(e)
        except (LookupError, UnicodeDecodeError):
            continue
    return content.decode("utf-8", "replace")


def _import_trafilatura():
    # trafilatura は読み込み時に urllib3 の SOCKS 対応を試し、PySocks がないと DependencyWarning を出す。
    # newsinfo は trafilatura の取得機能（プロキシを含む）を使わないので、この警告だけを抑える。
    import warnings
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message=".*SOCKS support in urllib3.*")
        import trafilatura
    return trafilatura


def extract(html_text: str, url: str | None = None) -> Extracted:
    trafilatura = _import_trafilatura()
    from .util import parse_date

    doc = trafilatura.bare_extraction(html_text, url=url, with_metadata=True, include_comments=False,
                                      include_tables=True, favor_precision=True)
    body = ""
    title = author = date = lang = None
    if doc is not None:
        get = (lambda k: getattr(doc, k, None)) if not isinstance(doc, dict) else doc.get
        body = (get("text") or "").strip()
        title = get("title")
        author = get("author")
        date = get("date")
        lang = get("language")
    if date and len(date) == 10:
        # 日付だけのとき: 正午 UTC とみなす（日本時間でも英国時間でも同じ日付になる）
        date += "T12:00:00+00:00"
    return Extracted(
        title=title, body=body, author=author, published_at=parse_date(date) if date else None,
        lang=lang, canonical_url=find_canonical(html_text), credit=detect_credit(body),
    )
