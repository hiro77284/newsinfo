"""URL の正規化とドメインの扱い."""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# 追跡用の引数（同じ記事が別 URL にならないよう取り除く）
TRACKING = re.compile(r"^(utm_|at_|fbclid$|gclid$|yclid$|mc_|ref$|ref_src$|cmpid$|ocid$|smid$|n_cid$|traffic_source$)", re.I)

# 2階層目が汎用ラベルになっている国別ドメイン（example.co.jp → 3ラベルで1組織）
SECOND_LEVEL = {"co", "or", "ne", "ac", "go", "gr", "ed", "lg", "ad", "com", "net", "org", "gov", "edu"}


def canon_url(u: str) -> str:
    p = urlsplit(u.strip())
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not TRACKING.match(k)]
    host = p.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = p.path or "/"
    if len(path) > 1:
        path = path.rstrip("/")
    return urlunsplit(((p.scheme or "https").lower(), host, path, urlencode(q), ""))


def host_of(u: str) -> str:
    h = urlsplit(u).netloc.lower().split("@")[-1].split(":")[0]
    return h[4:] if h.startswith("www.") else h


def registrable_domain(host: str) -> str:
    """example.co.jp / news.bbc.co.uk → bbc.co.uk のように、組織単位のドメインを返す（簡易版）."""
    parts = host.lower().strip(".").split(".")
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in SECOND_LEVEL:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def domain_candidates(host: str) -> list[str]:
    """news.bbc.co.uk → [news.bbc.co.uk, bbc.co.uk, co.uk] のように親ドメインを順に返す（照合用）."""
    parts = host.lower().split(".")
    return [".".join(parts[i:]) for i in range(len(parts) - 1)]
