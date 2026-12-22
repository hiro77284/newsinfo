"""設定ファイル（config.yaml）の読み込み."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass
class Config:
    data_dir: Path
    sources_file: Path
    themes_file: Path | None = None
    watchlist_file: Path | None = None
    user_agent: str = "newsinfo/0.1 (personal news clipping tool)"
    timezone: str = "Asia/Tokyo"
    # 同じドメインへの連続アクセスの間隔（秒）
    domain_delay: float = 3.0
    # 1回の collect で本文を取りに行く最大件数（溢れた分は次回）
    max_bodies: int = 200
    # 本文取得の再試行回数（これを超えたら failed のまま）
    max_body_attempts: int = 3
    # この文字数未満の本文は「冒頭のみ」（有料記事など）とみなす
    min_body_chars: int = 400
    # フィードの記事のうち、これより古いものは取り込まない（日数）
    max_age_days: int = 7
    http: dict = field(default_factory=dict)
    llm: dict = field(default_factory=dict)
    notify: dict = field(default_factory=dict)
    web: dict = field(default_factory=dict)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "newsinfo.db"

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def images_dir(self) -> Path:
        return self.data_dir / "images"


def load_config(path: str | os.PathLike | None) -> Config:
    """設定ファイルを読む。path が None なら環境変数 NEWSINFO_CONFIG、なければ既定値。"""
    path = path or os.environ.get("NEWSINFO_CONFIG")
    raw: dict = {}
    base = Path(".")
    if path:
        with open(path, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        base = Path(path).resolve().parent
    data_dir = Path(raw.get("data_dir") or os.environ.get("NEWSINFO_DATA_DIR") or "./data")
    sources_file = Path(raw.get("sources_file") or os.environ.get("NEWSINFO_SOURCES") or base / "sources.yaml")
    themes_file = Path(raw.get("themes_file") or os.environ.get("NEWSINFO_THEMES") or base / "themes.yaml")
    watchlist_file = Path(raw.get("watchlist_file") or os.environ.get("NEWSINFO_WATCHLIST") or base / "watchlist.yaml")
    d = Config(data_dir=data_dir, sources_file=sources_file, themes_file=themes_file, watchlist_file=watchlist_file)
    for k in ("user_agent", "timezone"):
        if raw.get(k):
            setattr(d, k, raw[k])
    for k, typ in (("domain_delay", float), ("max_bodies", int), ("max_body_attempts", int),
                   ("min_body_chars", int), ("max_age_days", int)):
        if raw.get(k) is not None:
            setattr(d, k, typ(raw[k]))
    d.http = raw.get("http") or {}
    d.llm = raw.get("llm") or {}
    d.notify = raw.get("notify") or {}
    d.web = raw.get("web") or {}
    return d
