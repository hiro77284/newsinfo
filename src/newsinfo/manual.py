"""手動投入: URL の登録（ブラウザから送られた HTML を含む）と SNS 投稿の貼り付け."""
from __future__ import annotations

import re
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .discard import restore_if_discarded
from .rawstore import RawStore
from .runner import CollectStats, DomainThrottle, exclude_patterns, fetch_one_body, save_page
from .sources import ensure_sns_source, resolve_source
from .store import add_version, get_article_id, insert_article, latest_version
from .stories import refresh_after_body
from .urls import canon_url
from .util import now_iso, parse_date, sha256

PLATFORMS = {"x", "facebook", "linkedin", "other"}


def add_url(conn: sqlite3.Connection, cfg: Config, url: str, *, html: bytes | None = None,
            client=None, fetch: bool = True) -> tuple[int, str]:
    """URL を記事として登録する。html があればそれを本文として保存（origin=browser）、
    なければ fetch=True のときその場で取得する。(記事 id, 状態) を返す."""
    url = canon_url(url)
    sid = resolve_source(conn, url)
    aid, _ = insert_article(conn, url=url, source_id=sid, origin="browser" if html else "manual")
    restore_if_discarded(conn, aid)
    a = conn.execute("SELECT * FROM articles WHERE id=?", (aid,)).fetchone()
    raw = RawStore(cfg.raw_dir)
    if html is not None:
        status = save_page(conn, cfg, raw, a, html, None, origin="browser")
        status = a["status"] if status == "kept" else status
    elif fetch and client is not None:
        stats = CollectStats()
        fetch_one_body(conn, cfg, client, DomainThrottle(0), stats, raw, a)
        status = conn.execute("SELECT status FROM articles WHERE id=?", (aid,)).fetchone()["status"]
    else:
        status = a["status"]
    conn.commit()
    return aid, status


@dataclass
class Captured:
    article_id: int
    status: str
    new: bool        # 初めて登録した記事か
    saved: bool      # 送られた HTML から本文を保存したか
    chars: int       # いま保存してある本文の文字数


def capture(conn: sqlite3.Connection, cfg: Config, url: str, *, title: str | None = None, html: str | None = None,
            client=None) -> Captured:
    """Chrome 拡張から送られたページを登録する。html がなければ URL だけの登録.

    - html は表示中の DOM を文字列にしたもの。元のページの文字コードの宣言が残っていても UTF-8 として扱う。
    - URL だけのときは、本文がまだない記事に限り、台帳で本文を取りに行く情報源ならその場で取得する。
    """
    if not re.match(r"https?://[^/\s]+", url.strip(), re.I):
        raise ValueError("http:// か https:// で始まるページだけ登録できます")
    url = canon_url(url)
    sid = resolve_source(conn, url)
    fetch_body = conn.execute("SELECT fetch_body FROM sources WHERE id=?", (sid,)).fetchone()["fetch_body"]
    auto_body = bool(fetch_body) and not any(p.search(url) for p in exclude_patterns(conn, sid))
    aid, new = insert_article(conn, url=url, source_id=sid, origin="browser" if html else "manual",
                              status="pending" if auto_body else "headline")
    restore_if_discarded(conn, aid)
    a = conn.execute("SELECT * FROM articles WHERE id=?", (aid,)).fetchone()
    before = latest_version(conn, aid)
    raw = RawStore(cfg.raw_dir)
    saved = False
    if html and a["kind"] != "sns_post":     # 貼り付けた SNS 投稿の本文は、ページの HTML で置き換えない
        status = save_page(conn, cfg, raw, a, html.encode("utf-8"), "text/html; charset=utf-8",
                           origin="browser")
        saved = status in ("ok", "partial")
    elif not html and auto_body and client is not None and a["status"] in ("pending", "failed"):
        fetch_one_body(conn, cfg, client, DomainThrottle(0), CollectStats(), raw, a)
    if title and title.strip():
        # ページのタイトルには媒体名などが付くので、フィードや本文から見出しが得られなかったときだけ使う
        conn.execute("UPDATE articles SET title=? WHERE id=? AND title IS NULL",
                     (title.strip()[:300], aid))
    v = latest_version(conn, aid)
    status = conn.execute("SELECT status FROM articles WHERE id=?", (aid,)).fetchone()["status"]
    if a["story_id"] and v and v["id"] != (before["id"] if before else None):
        refresh_after_body(conn, a["story_id"], aid)
    conn.commit()
    return Captured(aid, status, new, saved, v["chars"] if v else 0)


def fetch_article(conn: sqlite3.Connection, cfg: Config, article_id: int, client) -> tuple[str, str | None]:
    """人が選んだ1記事の本文を取りに行く。(状態, 取れなかった理由) を返す.

    見出しだけの情報源（fetch.body: false）でも取りに行く。取れなかったときは「見出しのみ」のままにして、
    収集のタイマーが自動で再試行しないようにする。
    """
    a = conn.execute("""SELECT a.*, COALESCE(s.fetch_manual, 1) AS fetch_manual FROM articles a
                        LEFT JOIN sources s ON s.id=a.source_id WHERE a.id=?""", (article_id,)).fetchone()
    if not a:
        raise ValueError(f"記事 {article_id} がありません")
    if a["discarded_at"]:
        raise ValueError(f"記事 {article_id} は破棄してあります")
    if a["kind"] == "sns_post" or not re.match(r"https?://", a["url"]):
        raise ValueError("この記事は本文を取りに行けません")
    if latest_version(conn, article_id):     # 二度押し・ほかの画面で取得済み
        return a["status"], None
    if not a["fetch_manual"]:                # 台帳で fetch.manual: false
        raise ValueError("サーバからの取得を断るサイトなので、本文を取りに行けません")
    fetch_one_body(conn, cfg, client, DomainThrottle(0), CollectStats(), RawStore(cfg.raw_dir), a, origin="request")
    if latest_version(conn, article_id):
        # 取りに行っている間に、ほかの記事群にまとめられていることがあるので読み直す
        sid = conn.execute("SELECT story_id FROM articles WHERE id=?", (article_id,)).fetchone()["story_id"]
        if sid:
            refresh_after_body(conn, sid, article_id)
    elif a["status"] == "headline":
        conn.execute("UPDATE articles SET status='headline' WHERE id=? AND status='failed'", (article_id,))
    conn.commit()
    now = conn.execute("SELECT status, fetch_error FROM articles WHERE id=?", (article_id,)).fetchone()
    return now["status"], now["fetch_error"]


def add_sns_post(conn: sqlite3.Connection, cfg: Config, *, platform: str, author_name: str, body: str,
                 handle: str | None = None, url: str | None = None, posted_at: str | None = None,
                 image: Path | None = None) -> tuple[int, bool]:
    """SNS 投稿の本文を登録する。(記事 id, 新規かどうか) を返す。同じ URL（URL がなければ同じ本文）は1件にまとめる."""
    if platform not in PLATFORMS:
        raise ValueError(f"platform は {', '.join(sorted(PLATFORMS))} のいずれかです")
    body = body.strip()
    if not body:
        raise ValueError("本文が空です")
    key = canon_url(url) if url else f"manual:sns/{platform}/{sha256(author_name + chr(0) + body)[:16]}"
    existed = get_article_id(conn, key) is not None
    sid = ensure_sns_source(conn, platform, author_name, handle)
    posted = parse_date(posted_at) if posted_at else None
    if posted_at and not posted:
        raise ValueError(f"投稿日時を解釈できません: {posted_at}（例: 2026-12-13T08:30+09:00）")
    title = body.splitlines()[0][:80]
    aid, _ = insert_article(conn, url=key, source_id=sid, origin="manual", kind="sns_post", title=title,
                            published_at=posted or now_iso(), author=author_name, status="ok")
    restore_if_discarded(conn, aid)
    a = conn.execute("SELECT kind, story_id FROM articles WHERE id=?", (aid,)).fetchone()
    if a["kind"] != "sns_post":     # 同じ URL をふつうのページとして登録済みだった: 投稿の内容に置き換える
        conn.execute("""UPDATE articles SET kind='sns_post', source_id=?, title=?, author=?, status='ok',
                          published_at=COALESCE(?, published_at), updated_at=? WHERE id=?""",
                     (sid, title, author_name, posted, now_iso(), aid))
    if add_version(conn, aid, body=body, origin="manual", title=title) and a["story_id"]:
        refresh_after_body(conn, a["story_id"], aid)
    img_rel = None
    if image:
        dest_dir = cfg.images_dir / "sns"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{aid}_{sha256(image.read_bytes())[:12]}{image.suffix.lower()}"
        shutil.copyfile(image, dest)
        img_rel = str(dest.relative_to(cfg.data_dir))
    conn.execute(
        """INSERT INTO sns_posts (article_id, platform, author_name, author_handle, posted_at, image_path)
           VALUES (?,?,?,?,?,?) ON CONFLICT(article_id) DO UPDATE SET
             author_handle=COALESCE(excluded.author_handle, author_handle),
             posted_at=COALESCE(excluded.posted_at, posted_at), image_path=COALESCE(excluded.image_path, image_path)""",
        (aid, platform, author_name, handle, posted, img_rel))
    conn.commit()
    return aid, not existed
