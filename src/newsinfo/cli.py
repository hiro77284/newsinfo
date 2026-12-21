"""コマンドライン: newsinfo <command>"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import load_config
from .db import connect
from .feeds import SitemapIndex, parse_any
from .manual import PLATFORMS, add_sns_post, add_url
from .rawstore import RawStore
from .runner import CollectStats, DomainThrottle, collect_feeds, fetch_bodies, make_client
from .sources import load_sources, sync_sources
from .store import latest_version

STATUS_JA = {"pending": "本文待ち", "ok": "本文あり", "partial": "冒頭のみ", "headline": "見出しのみ",
             "failed": "取得失敗", "deleted": "削除済み"}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="newsinfo", description="一般ニュース事案の収集・整理ツール")
    p.add_argument("-c", "--config", help="設定ファイル（省略時は環境変数 NEWSINFO_CONFIG）")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="DB を初期化し、情報源台帳を読み込む")

    s = sub.add_parser("sources", help="情報源台帳の操作")
    s.add_argument("action", choices=["sync", "list", "unknown"], nargs="?", default="list",
                   help="sync=台帳を DB に反映 / list=一覧 / unknown=自動登録された未分類の情報源")

    ck = sub.add_parser("check-sources", help="台帳の各フィードを1回取得して、使えるかを確かめる（DB には保存しない）")
    ck.add_argument("--source", action="append", help="情報源 id（複数可）")

    c = sub.add_parser("collect", help="フィードを取得して記事を登録し、本文を取りに行く")
    c.add_argument("--source", action="append", help="情報源 id（複数可）")
    c.add_argument("--force", action="store_true", help="取得間隔や ETag を無視して取り直す")
    c.add_argument("--no-body", action="store_true", help="本文は取りに行かない")

    b = sub.add_parser("bodies", help="本文が未取得の記事の本文を取りに行く")
    b.add_argument("--limit", type=int)
    b.add_argument("--id", type=int, action="append", help="記事 id を指定して取り直す")

    a = sub.add_parser("add", help="URL を手動で登録する（その場で本文を取得）")
    a.add_argument("url")
    a.add_argument("--html", type=Path, help="ブラウザで保存した HTML ファイルを本文として使う（購読記事など）")
    a.add_argument("--no-fetch", action="store_true", help="登録だけして本文は取りに行かない")

    po = sub.add_parser("post", help="SNS 投稿の本文を貼り付けて登録する（本文は標準入力または --file）")
    po.add_argument("--platform", required=True, choices=sorted(PLATFORMS))
    po.add_argument("--author", required=True, help="投稿者の表示名")
    po.add_argument("--handle", help="アカウント名（@xxx）")
    po.add_argument("--url", help="投稿の URL")
    po.add_argument("--posted-at", help="投稿日時（例: 2026-12-13T08:30+09:00）")
    po.add_argument("--image", type=Path, help="スクリーンショット")
    po.add_argument("--file", type=Path, help="本文のテキストファイル（省略時は標準入力）")

    ls = sub.add_parser("list", help="記事の一覧")
    ls.add_argument("--source")
    ls.add_argument("--status", choices=sorted(STATUS_JA))
    ls.add_argument("--kind", choices=["article", "sns_post"])
    ls.add_argument("--days", type=int, default=1)
    ls.add_argument("--limit", type=int, default=50)

    sh = sub.add_parser("show", help="記事を1件表示する")
    sh.add_argument("id", type=int)
    sh.add_argument("--versions", action="store_true", help="版の一覧も出す")

    sub.add_parser("status", help="フィードごとの取得状況と記事の件数")

    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # trafilatura は本文のないページ（動画など）で "discarding data" を WARNING で出す。
    # 本文が取れなかったことは記事の状態（取得失敗）で分かるので、ここでは ERROR 以上だけ出す
    logging.getLogger("trafilatura").setLevel(logging.ERROR)
    cfg = load_config(args.config)
    conn = connect(cfg.db_path)
    tz = ZoneInfo(cfg.timezone)

    def local(ts: str | None) -> str:
        if not ts:
            return "-"
        return datetime.fromisoformat(ts).astimezone(tz).strftime("%m/%d %H:%M")

    def sync() -> None:
        if cfg.sources_file.exists():
            sync_sources(conn, load_sources(cfg.sources_file))
        else:
            logging.warning("情報源台帳がありません: %s", cfg.sources_file)

    if args.cmd == "init":
        sync()
        print(f"DB: {cfg.db_path}")
        return 0

    if args.cmd == "sources":
        if args.action == "sync":
            sync()
            print("台帳を反映しました")
            return 0
        where = "WHERE auto=1" if args.action == "unknown" else ""
        rows = conn.execute(f"""SELECT s.*, (SELECT COUNT(*) FROM articles a WHERE a.source_id=s.id) AS n
                                FROM sources s {where} ORDER BY n DESC, s.id""").fetchall()
        for r in rows:
            flag = "" if r["enabled"] else "（無効）"
            print(f"{r['id']:<28} {r['kind']:<12} 記事{r['n']:>5}  {r['name']}{flag}")
        if args.action == "unknown" and rows:
            print("\n未分類の情報源です。よく出るものは sources.yaml に追記して分類してください。")
        return 0

    if args.cmd == "check-sources":
        return check_sources(cfg, args.source)

    if args.cmd in ("collect", "bodies"):
        sync()
        client = make_client(cfg)
        throttle = DomainThrottle(cfg.domain_delay)
        stats = CollectStats()
        try:
            if args.cmd == "collect":
                collect_feeds(conn, cfg, client, throttle, stats, args.source, args.force)
                if not args.no_body:
                    fetch_bodies(conn, cfg, client, throttle, stats, RawStore(cfg.raw_dir))
            else:
                fetch_bodies(conn, cfg, client, throttle, stats, RawStore(cfg.raw_dir), args.limit, args.id)
        finally:
            client.close()
        print(f"フィード: 成功 {stats.feeds_ok} / 失敗 {stats.feeds_failed} / 間隔待ち {stats.feeds_skipped}　"
              f"新規記事 {stats.new_articles}　本文: 取得 {stats.bodies_ok} / 冒頭のみ {stats.bodies_partial} / "
              f"失敗 {stats.bodies_failed}")
        for e in stats.errors:
            print(f"  失敗: {e}")
        return 1 if stats.feeds_failed and not stats.feeds_ok else 0

    if args.cmd == "add":
        html = args.html.read_bytes() if args.html else None
        client = None if (html or args.no_fetch) else make_client(cfg)
        try:
            aid, status = add_url(conn, cfg, args.url, html=html, client=client, fetch=not args.no_fetch)
        finally:
            if client:
                client.close()
        print(f"記事 {aid} を登録しました（{STATUS_JA.get(status, status)}）")
        return 0 if status != "failed" else 1

    if args.cmd == "post":
        body = args.file.read_text(encoding="utf-8") if args.file else sys.stdin.read()
        try:
            aid, new = add_sns_post(conn, cfg, platform=args.platform, author_name=args.author, body=body,
                                    handle=args.handle, url=args.url, posted_at=args.posted_at, image=args.image)
        except ValueError as e:
            print(f"エラー: {e}", file=sys.stderr)
            return 2
        print(f"投稿 {aid} を{'登録' if new else '更新'}しました")
        return 0

    if args.cmd == "list":
        since = (datetime.now(timezone.utc) - timedelta(days=args.days)).isoformat()
        q = ["SELECT a.*, s.name AS src FROM articles a LEFT JOIN sources s ON s.id=a.source_id "
             "WHERE COALESCE(a.published_at, a.first_seen_at) >= ?"]
        params: list = [since]
        for col, val in (("a.source_id", args.source), ("a.status", args.status), ("a.kind", args.kind)):
            if val:
                q.append(f"AND {col}=?")
                params.append(val)
        q.append("ORDER BY COALESCE(a.published_at, a.first_seen_at) DESC LIMIT ?")
        params.append(args.limit)
        for r in conn.execute(" ".join(q), params).fetchall():
            print(f"{r['id']:>6} {local(r['published_at'] or r['first_seen_at'])} "
                  f"[{STATUS_JA.get(r['status'], r['status'])}] {(r['src'] or r['source_id'] or '-')[:16]:<16} "
                  f"{r['title'] or r['url']}")
        return 0

    if args.cmd == "show":
        r = conn.execute("SELECT a.*, s.name AS src FROM articles a LEFT JOIN sources s ON s.id=a.source_id "
                         "WHERE a.id=?", (args.id,)).fetchone()
        if not r:
            print("見つかりません", file=sys.stderr)
            return 1
        print(f"# {r['title'] or '(見出しなし)'}")
        print(f"URL: {r['url']}")
        if r["canonical_url"]:
            print(f"正規 URL: {r['canonical_url']}")
        print(f"情報源: {r['src'] or r['source_id']}　種類: {r['kind']}　言語: {r['lang'] or '-'}　"
              f"公開: {local(r['published_at'])}　状態: {STATUS_JA.get(r['status'], r['status'])}")
        if r["credit"]:
            print(f"配信元クレジット: {r['credit']}")
        if r["fetch_error"]:
            print(f"取得エラー: {r['fetch_error']}")
        sp = conn.execute("SELECT * FROM sns_posts WHERE article_id=?", (r["id"],)).fetchone()
        if sp:
            print(f"SNS: {sp['platform']}　投稿者: {sp['author_name']} {sp['author_handle'] or ''}　"
                  f"画像: {sp['image_path'] or '-'}")
        if args.versions:
            for v in conn.execute("SELECT * FROM article_versions WHERE article_id=? ORDER BY id", (r["id"],)):
                print(f"  版 {v['id']}: {local(v['fetched_at'])} {v['origin']} {v['chars']}字")
        v = latest_version(conn, r["id"])
        print()
        print(v["body"] if v else (r["summary"] or "(本文なし)"))
        return 0

    if args.cmd == "status":
        print("フィード:")
        for f in conn.execute("""SELECT f.*, s.name FROM feeds f JOIN sources s ON s.id=f.source_id
                                 WHERE f.enabled=1 ORDER BY f.source_id""").fetchall():
            if f["last_error"]:
                state = f"失敗{f['fail_count']}回: {f['last_error'][:60]}"
            else:
                state = "OK" if f["last_success"] else "未取得"
            print(f"  {f['source_id']:<16} {(f['label'] or '')[:14]:<14} 最終成功 {local(f['last_success'])}  "
                  f"{f['last_items'] if f['last_items'] is not None else '-':>4}件  {state}")
        print("記事（状態別）:")
        for r in conn.execute("SELECT status, COUNT(*) n FROM articles GROUP BY status ORDER BY n DESC"):
            print(f"  {STATUS_JA.get(r['status'], r['status'])}: {r['n']}")
        return 0
    return 0


def check_sources(cfg, only: list[str] | None) -> int:
    """台帳の各フィードを1回取得し、件数・最新の見出し・エラーを表示する（初期情報源の取得確認用）."""
    defs = load_sources(cfg.sources_file)
    client = make_client(cfg)
    throttle = DomainThrottle(cfg.domain_delay)
    bad = 0
    try:
        for d in defs:
            if only and d.id not in only:
                continue
            if not d.feeds:
                print(f"- {d.id}: フィードなし（手動投入・検索フィードのみ）")
            for fd in d.feeds:
                label = f"{d.id} {fd.label or ''}".strip()
                if not (fd.enabled and d.enabled):
                    print(f"- {label}: 無効（enabled: false）")
                    continue
                try:
                    throttle.wait(fd.url)
                    r = client.get(fd.url)
                    res = parse_any(r.content, fd.type, r.url, fd.options)
                    if isinstance(res, SitemapIndex):
                        print(f"○ {label}: サイトマップのインデックス（子 {len(res.urls)} 件） 先頭: {res.urls[:1]}")
                        continue
                    latest = max((i.published_at or "" for i in res), default="")
                    first = res[0].title if res else "-"
                    old = latest and latest < (datetime.now(timezone.utc) - timedelta(days=cfg.max_age_days)).isoformat()
                    mark = "△" if old else "○"
                    note = f"　※最新の記事が {cfg.max_age_days} 日より前です。更新が止まったフィードかもしれません" if old else ""
                    print(f"{mark} {label}: {len(res)}件　最新 {latest or '-'}　例: {first}{note}")
                    if old:
                        bad += 1
                except Exception as e:  # 確認用なので種類を問わず表示して続ける
                    bad += 1
                    print(f"× {label}: {type(e).__name__}: {str(e)[:150]}　({fd.url})")
    finally:
        client.close()
    return 1 if bad else 0
