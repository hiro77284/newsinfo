from __future__ import annotations

import hashlib
import html
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# 時差の書かれていない日時をどの時間帯とみなすか（官公庁の RDF などは日本時間で時差なしのことがある）
NAIVE_TZ = ZoneInfo("Asia/Tokyo")


def parse_date(s: str | None) -> str | None:
    """RFC 822 / ISO 8601 / 日付のみ を UTC の ISO 文字列にする。解釈できなければ None。
    時差のない日時は NAIVE_TZ（日本時間）とみなす。"""
    if not s:
        return None
    s = s.strip()
    d = None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        try:
            d = parsedate_to_datetime(s)
        except (TypeError, ValueError, IndexError):
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=NAIVE_TZ)
    return d.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def sha256(s: str | bytes) -> str:
    if isinstance(s, str):
        s = s.encode("utf-8")
    return hashlib.sha256(s).hexdigest()


_ENTITY = re.compile(r"&(#\d+|#x[0-9a-fA-F]+|[a-zA-Z]+);")


def unescape_all(s: str | None) -> str | None:
    """HTML の文字参照を戻す。二重に符号化されたもの（&amp;#39; など。BBC のフィードで実例）も戻す."""
    if not s:
        return s
    for _ in range(3):
        if not _ENTITY.search(s):
            break
        s = html.unescape(s)
    return s
