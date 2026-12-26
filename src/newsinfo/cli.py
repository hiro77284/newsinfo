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
from .discard import discard_article, discard_story, restore_articles
from .feeds import SitemapIndex, parse_any, split_skipped
from .manual import PLATFORMS, add_sns_post, add_url
from .rawstore import RawStore
from .runner import CollectStats, DomainThrottle, collect_feeds, fetch_bodies, make_client
from .sources import load_sources, sync_sources
from .store import latest_version
from .stories import assign_stories
from .themes import (assign_cases, close_case, create_case, decide, load_themes, reopen_case, resolve_case,
                     sync_themes)
from .views import list_cases, review, show_story, view_case
from . import notify
from .digest import build_digest
from .llm import LlmConfig, OllamaClient
from .pipeline import run_llm, tag_new_stories
from .stories import split_article
from .watchlist import load_watchlist, sync_watchlist, unknown_names

STATUS_JA = {"pending": "本文待ち", "ok": "本文あり", "partial": "冒頭のみ", "headline": "見出しのみ",
             "failed": "取得失敗", "deleted": "削除済み"}


def run_web(cfg, host: str | None, port: int | None) -> int:
    import os
    try:
        from .web import serve
    except ImportError as e:
        print(f"Web 画面に必要なパッケージがありません（{e.name}）。pip install 'newsinfo[web]' を実行してください",
              file=sys.stderr)
        return 1
    web = cfg.web or {}
    host = host or web.get("host") or "127.0.0.1"
    port = port or int(web.get("port") or 8766)
    if host not in ("127.0.0.1", "localhost", "::1") and not os.environ.get("NEWSINFO_WEB_PASSWORD"):
        print("注意: サーバの外から接続できる設定ですが、NEWSINFO_WEB_PASSWORD が未設定のため認証がありません",
              file=sys.stderr)
    serve(cfg, host, port)
    return 0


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

    ls.add_argument("--discarded", action="store_true", help="破棄した記事だけを出す（期間は記事の日時で数える）")

    di = sub.add_parser("discard", help="記事を破棄する（一覧・検索に出さず、次の収集でも戻さない）")
    di.add_argument("id", type=int, nargs="+", help="記事の番号（--group なら記事群の番号）")
    how = di.add_mutually_exclusive_group()
    how.add_argument("--group", action="store_true", help="記事群の記事をすべて破棄する")
    how.add_argument("--undo", action="store_true", help="破棄した記事を元に戻す")

    sh = sub.add_parser("show", help="記事を1件表示する")
    sh.add_argument("id", type=int)
    sh.add_argument("--versions", action="store_true", help="版の一覧も出す")

    sub.add_parser("status", help="フィードごとの取得状況と記事の件数")

    th = sub.add_parser("themes", help="テーマ台帳（themes.yaml）の操作")
    th.add_argument("action", choices=["sync", "list"], nargs="?", default="list")

    asg = sub.add_parser("assign", help="記事を記事群にまとめ、テーマ・事案に振り分ける（collect の後にも自動で動く）")
    asg.add_argument("--redo", help="このテーマ・事案（番号かテーマ id）の振り分けをやり直す")
    asg.add_argument("--days", type=int, default=30, help="--redo で対象にする期間（日）")

    vw = sub.add_parser("view", help="テーマ・事案の最近の記事群を表示する")
    vw.add_argument("ref", help="テーマ id（ukraine など）または事案の番号")
    vw.add_argument("--days", type=int, default=7)
    vw.add_argument("--pending", action="store_true", help="確認待ちも出す")

    cs = sub.add_parser("case", help="事案の操作")
    csub = cs.add_subparsers(dest="case_cmd", required=True)
    cn = csub.add_parser("new", help="事案を作る")
    cn.add_argument("name")
    cn.add_argument("--kw", action="append", required=True, help="キーワード（複数可）")
    cn.add_argument("--exclude", action="append", help="除外キーワード（複数可）")
    cn.add_argument("--theme", help="親テーマ（テーマ id）")
    cn.add_argument("--days", type=int, default=30, help="作成時にさかのぼって振り分ける期間（日）")
    csub.add_parser("list", help="テーマ・事案の一覧")
    cc = csub.add_parser("close", help="事案を終了する（振り分けの対象から外す）")
    cc.add_argument("ref")
    cr = csub.add_parser("reopen", help="終了した事案を再開し、終えていた間の記事群も振り分ける")
    cr.add_argument("ref")
    for name, hlp in (("add", "記事群をテーマ・事案に付ける"), ("remove", "記事群をテーマ・事案から外す")):
        x = csub.add_parser(name, help=hlp)
        x.add_argument("ref")
        x.add_argument("story", type=int, nargs="+", help="記事群の番号（newsinfo view で [ ] 内に出る番号）")

    rv = sub.add_parser("review", help="確認待ちを1件ずつ承認・却下する")
    rv.add_argument("ref", nargs="?", help="テーマ・事案を絞る")
    rv.add_argument("--list", action="store_true", help="一覧だけ出す（対話しない）")

    so = sub.add_parser("group", aliases=["story"], help="記事群（同じ内容の記事の束）を表示する")
    so.add_argument("id", type=int, help="記事群の番号（split のときは記事の番号）")
    so.add_argument("--split", action="store_true",
                    help="この番号の記事を今の記事群から外して、単独の記事群にする（誤ってまとめられたとき）")

    lm = sub.add_parser("llm", help="LLM（Ollama）で埋め込み・抽出・名寄せを行い、振り分け直す")
    lm.add_argument("--limit", type=int, help="今回抽出する最大件数")
    lm.add_argument("--check", action="store_true", help="Ollama への接続とモデルの有無だけ確認する")

    wl = sub.add_parser("watchlist", help="注目対象台帳（watchlist.yaml）の操作")
    wl.add_argument("action", choices=["sync", "list", "unknown"], nargs="?", default="list",
                    help="unknown=台帳にない固有名詞のうち、直近7日によく出たもの（追加候補）")

    dg = sub.add_parser("digest", help="日次まとめを作る")
    dg.add_argument("--hours", type=int, default=24)
    dg.add_argument("--send", action="store_true", help="Slack・メールに送る（未設定なら標準出力のみ）")

    tn = sub.add_parser("test-notify", help="Slack・メールにテストメッセージを送って設定を確かめる")
    tn.add_argument("--no-mail", action="store_true")

    wb = sub.add_parser("web", help="Web 画面を起動する（pip install 'newsinfo[web]' が必要）")
    wb.add_argument("--host", help="待ち受けるアドレス（既定は config.yaml の web.host、なければ 127.0.0.1）")
    wb.add_argument("--port", type=int, help="ポート（既定は web.port、なければ 8766）")

    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # trafilatura は本文のないページ（動画など）で "discarding data" を WARNING で出す。
    # 本文が取れなかったことは記事の状態（取得失敗）で分かるので、ここでは ERROR 以上だけ出す
    logging.getLogger("trafilatura").setLevel(logging.ERROR)
    cfg = load_config(args.config)
    if args.cmd == "web":
        return run_web(cfg, args.host, args.port)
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

    def sync_th() -> list[int]:
        if cfg.themes_file and cfg.themes_file.exists():
            return sync_themes(conn, load_themes(cfg.themes_file))
        logging.info("テーマ台帳がありません: %s", cfg.themes_file)
        return []

    def sync_wl() -> None:
        if cfg.watchlist_file and cfg.watchlist_file.exists():
            sync_watchlist(conn, load_watchlist(cfg.watchlist_file))

    def run_assign() -> None:
        sync_wl()
        changed = sync_th()
        s1 = assign_stories(conn)
        tag_new_stories(conn)
        s2 = assign_cases(conn)
        if changed:
            s3 = assign_cases(conn, case_ids=changed, days=30)
            s2.auto += s3.auto
            s2.pending += s3.pending
        print(f"記事群: 新規 {s1.new_stories} / 既存の記事群に追加 {s1.joined}　振り分け: 自動 {s2.auto} / 確認待ち {s2.pending}"
              + (f"（定義の変わったテーマ {len(changed)} 件は直近30日を振り分け直し）" if changed else ""))

    if args.cmd == "init":
        sync()
        sync_wl()
        sync_th()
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
        run_assign()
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
        q.append(f"AND a.discarded_at IS {'NOT ' if args.discarded else ''}NULL")
        for col, val in (("a.source_id", args.source), ("a.status", args.status), ("a.kind", args.kind)):
            if val:
                q.append(f"AND {col}=?")
                params.append(val)
        q.append("ORDER BY COALESCE(a.published_at, a.first_seen_at) DESC LIMIT ?")
        params.append(args.limit)
        for r in conn.execute(" ".join(q), params).fetchall():
            print(f"{r['id']:>6} {local(r['published_at'] or r['first_seen_at'])} "
                  f"[{STATUS_JA.get(r['status'], r['status'])}] {(r['src'] or r['source_id'] or '-')[:16]:<16} "
                  f"{r['title_user'] or r['title'] or r['url']}")
        return 0

    if args.cmd == "discard":
        if args.undo:
            n = restore_articles(conn, args.id)
            run_assign()
            print(f"記事 {n} 本を元に戻しました")
            return 0 if n else 1
        n = bad = 0
        for i in args.id:
            try:
                n += discard_story(conn, i) if args.group else discard_article(conn, i)
            except ValueError as e:
                bad = 1
                print(f"エラー: {e}", file=sys.stderr)
        run_assign()
        print(f"記事 {n} 本を破棄しました（元に戻すときは newsinfo discard --undo 記事番号）")
        return bad

    if args.cmd == "show":
        r = conn.execute("SELECT a.*, s.name AS src FROM articles a LEFT JOIN sources s ON s.id=a.source_id "
                         "WHERE a.id=?", (args.id,)).fetchone()
        if not r:
            print("見つかりません", file=sys.stderr)
            return 1
        print(f"# {r['title_user'] or r['title'] or '(見出しなし)'}")
        if r["title_user"]:
            print(f"元の見出し: {r['title'] or '(見出しなし)'}")
        print(f"URL: {r['url']}")
        if r["canonical_url"]:
            print(f"正規 URL: {r['canonical_url']}")
        print(f"情報源: {r['src'] or r['source_id']}　種類: {r['kind']}　言語: {r['lang'] or '-'}　"
              f"公開: {local(r['published_at'])}　状態: {STATUS_JA.get(r['status'], r['status'])}")
        if r["discarded_at"]:
            print(f"破棄: {local(r['discarded_at'])}")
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

    if args.cmd == "themes":
        if args.action == "sync":
            changed = sync_th()
            msg = f"テーマ台帳を反映しました（新設・定義の変わったテーマ {len(changed)} 件）"
            if changed:
                # 指紋はもう更新済みなので、ここで振り分け直さないと次の assign では気づけない
                s = assign_cases(conn, case_ids=changed, days=30)
                msg += f"。直近30日を振り分け直しました: 自動 {s.auto} / 確認待ち {s.pending}"
            print(msg)
            return 0
        return list_cases(conn, local, themes_only=True)

    if args.cmd == "assign":
        if args.redo:
            sync_th()
            c = resolve_case(conn, args.redo)
            if not c:
                print("テーマ・事案が見つかりません", file=sys.stderr)
                return 1
            s = assign_cases(conn, case_ids=[c["id"]], days=args.days)
            print(f"{c['name']}: 自動 {s.auto} / 確認待ち {s.pending}")
            return 0
        run_assign()
        return 0

    if args.cmd == "view":
        return view_case(conn, args.ref, args.days, args.pending, local)

    if args.cmd == "case":
        if args.case_cmd == "new":
            parent = None
            if args.theme:
                p = resolve_case(conn, args.theme)
                if not p or p["level"] != "theme":
                    print(f"テーマが見つかりません: {args.theme}", file=sys.stderr)
                    return 1
                parent = p["id"]
            try:
                cid = create_case(conn, args.name, args.kw, args.exclude, parent)
            except ValueError as e:
                print(e, file=sys.stderr)
                return 1
            s = assign_cases(conn, case_ids=[cid], days=args.days)
            print(f"事案 {cid}「{args.name}」を作りました（直近{args.days}日: 自動 {s.auto} / 確認待ち {s.pending}）")
            return 0
        if args.case_cmd == "list":
            return list_cases(conn, local)
        c = resolve_case(conn, args.ref)
        if not c:
            print("テーマ・事案が見つかりません", file=sys.stderr)
            return 1
        if args.case_cmd == "close":
            if c["level"] == "theme":
                print("テーマは閉じられません（themes.yaml で enabled: false にしてください）", file=sys.stderr)
                return 1
            close_case(conn, c["id"])
            print(f"事案 {c['id']} を終了しました")
            return 0
        if args.case_cmd == "reopen":
            try:
                s, days = reopen_case(conn, c["id"])
            except ValueError as e:
                print(e, file=sys.stderr)
                return 1
            print(f"事案 {c['id']}「{c['name']}」を再開しました（直近{days}日: 自動 {s.auto} / 確認待ち {s.pending}）")
            return 0
        for sid in args.story:
            decide(conn, c["id"], sid, accept=(args.case_cmd == "add"))
        print(f"{c['name']}: {len(args.story)} 件を{'付けました' if args.case_cmd == 'add' else '外しました'}")
        return 0

    if args.cmd == "review":
        return review(conn, args.ref, args.list)

    if args.cmd in ("group", "story"):
        if args.split:
            new = split_article(conn, args.id)
            print(f"記事 {args.id} を記事群 {new} に分けました（以後、埋め込みでまとめ直しません）")
            return 0
        return show_story(conn, args.id, local)

    if args.cmd == "llm":
        lc = LlmConfig.from_config(cfg)
        if args.check:
            if lc is None:
                print("LLM が未設定です（config.yaml の llm.url か環境変数 OLLAMA_URL）")
                return 1
            c = OllamaClient(lc)
            try:
                names = c.models()
            except Exception as e:
                print(f"Ollama に接続できません: {e}")
                return 1
            finally:
                c.close()
            for m in (lc.model, lc.embed_model):
                if m:
                    print(f"{'○' if OllamaClient.has(names, m) else '×'} {m}")
            return 0
        sync_wl()
        sync_th()
        st = run_llm(conn, lc, limit=args.limit)
        if st.skipped_reason:
            print(st.skipped_reason)
            return 0
        print(f"埋め込み {st.embedded}件　分野判定 {st.classified}件　抽出 {st.extracted}件　見出しの翻訳 {st.titles}件（失敗 {st.errors}）　日英などでまとめた記事群 {st.merged}件　"
              f"振り分け: 自動 {st.assigned_auto} / 確認待ち {st.assigned_pending}")
        return 0

    if args.cmd == "watchlist":
        if args.action == "sync":
            sync_wl()
            print("注目対象台帳を反映しました")
            return 0
        if args.action == "unknown":
            for k, n, c in unknown_names(conn):
                print(f"{c:>4}回  {k:<14} {n}")
            return 0
        for r in conn.execute("""SELECT w.*, (SELECT COUNT(*) FROM story_entities se WHERE se.entity_id=w.id) AS n
                                 FROM watch_entities w ORDER BY n DESC, w.id"""):
            print(f"{r['id']:<28} 記事群 {r['n']:>5}  {r['name']}")
        return 0

    if args.cmd == "digest":
        subject, body = build_digest(conn, cfg.timezone, args.hours,
                                     int((cfg.notify or {}).get("failure_alert_after", 3)))
        print(body)
        if args.send:
            sent, errors = notify.send_all(subject, body)
            if not sent and not errors:
                print("\n（送信先が未設定のため送っていません: NEWSINFO_SLACK_WEBHOOK / NEWSINFO_SMTP_HOST など）")
            for e in errors:
                print(f"送信失敗: {e}", file=sys.stderr)
            return 1 if errors else 0
        return 0

    if args.cmd == "test-notify":
        sent, errors = notify.send_all("[newsinfo] テスト", "newsinfo からのテストメッセージです。", mail=not args.no_mail)
        print("送信: " + ("、".join(sent) if sent else "なし（送信先が未設定）"))
        for e in errors:
            print(f"失敗: {e}", file=sys.stderr)
        return 1 if errors else 0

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
        for r in conn.execute("SELECT status, COUNT(*) n FROM articles WHERE discarded_at IS NULL GROUP BY status ORDER BY n DESC"):
            print(f"  {STATUS_JA.get(r['status'], r['status'])}: {r['n']}")
        n = conn.execute("SELECT COUNT(*) FROM articles WHERE discarded_at IS NOT NULL").fetchone()[0]
        if n:
            print(f"  破棄した記事: {n}")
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
                    res, n_skip = split_skipped(res, fd.options)
                    skipped = f"（ほかに取り込まないもの {n_skip}件）" if n_skip else ""
                    latest = max((i.published_at or "" for i in res), default="")
                    first = res[0].title if res else "-"
                    old = latest and latest < (datetime.now(timezone.utc) - timedelta(days=cfg.max_age_days)).isoformat()
                    mark = "△" if old else "○"
                    note = f"　※最新の記事が {cfg.max_age_days} 日より前です。更新が止まったフィードかもしれません" if old else ""
                    print(f"{mark} {label}: {len(res)}件{skipped}　最新 {latest or '-'}　例: {first}{note}")
                    if old:
                        bad += 1
                except Exception as e:  # 確認用なので種類を問わず表示して続ける
                    bad += 1
                    print(f"× {label}: {type(e).__name__}: {str(e)[:150]}　({fd.url})")
    finally:
        client.close()
    return 1 if bad else 0
