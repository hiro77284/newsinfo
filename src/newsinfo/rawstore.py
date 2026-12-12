"""取得した原本の保存: raw/<source>/<YYYY>/<MM>/<DD>/<時刻>_<hash>.<ext>.gz（secinfo から流用）"""
from __future__ import annotations

import gzip
import hashlib
from datetime import datetime, timezone
from pathlib import Path


class RawStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    def save(self, source: str, content: bytes, ext: str = "bin") -> tuple[str, str]:
        """保存して (相対パス, sha256) を返す。同じ内容は同じ日付ディレクトリに1つだけ残す。"""
        now = datetime.now(timezone.utc)
        sha = hashlib.sha256(content).hexdigest()
        rel = Path(source) / f"{now:%Y}" / f"{now:%m}" / f"{now:%d}" / f"{now:%H%M%S}_{sha[:12]}.{ext}.gz"
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        # 同じ日に同じ内容があれば書かない
        existing = list(path.parent.glob(f"*_{sha[:12]}.{ext}.gz"))
        if existing:
            return str(existing[0].relative_to(self.root)), sha
        with gzip.open(path, "wb") as f:
            f.write(content)
        return str(rel), sha

    def load(self, rel: str) -> bytes:
        with gzip.open(self.root / rel, "rb") as f:
            return f.read()
