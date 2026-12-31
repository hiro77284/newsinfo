"""Web 画面（構想書 10章）。CLI と同じ関数を通して、見る・承認／却下・事案を作る（キーワードを変える）・手動で登録する.

- FastAPI + Jinja2。フォームの送信だけで動く作り（secinfo と同じ）。JavaScript を使うのは、キー操作と
  左右分割のある確認待ち（review.html）と、記事群のタブを閉じる・検索結果をまとめて選ぶ小さな処理だけ。
- 既定はサーバ自身（127.0.0.1:8766）だけで待ち受け、SSH のポート転送で見る。
  LAN に公開するときは環境変数 NEWSINFO_WEB_PASSWORD を設定すると Basic 認証がかかる。
- /api/ は Chrome 拡張（extension/）の受け口。環境変数 NEWSINFO_CAPTURE_TOKEN のトークンで認証する
  （Basic 認証とは別。未設定なら受け付けない）。
- DB はリクエストごとに開いて閉じる（収集・LLM のタイマーと同時に動いてよい）。
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import secrets
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urlparse
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from .config import Config
from .db import connect, open_db
from .detail import Describer, fetch_error_ja
from .discard import discard_article, discard_story, list_discarded, restore_articles, restore_story
from .llm import SUGGEST_TIMEOUT, LlmConfig, OllamaClient, latest_extract, suggest_keywords, title_ja
from .manual import PLATFORMS, add_sns_post, add_url, capture, fetch_article
from .pipeline import tag_new_stories
from .search import KINDS, Query, build as build_query, hints as search_hints
from .store import latest_version
from .stories import MARKS, TITLE_MAX, assign_stories, marks_of, set_mark, set_title, split_article
from .themes import (BulkDecision, DuplicateCase, assign_cases, close_case, create_case, decide, decide_many, delete_case,
                     reopen_case, resolve_case, undo_decision, undo_many, update_case)

log = logging.getLogger(__name__)
TEMPLATES = Path(__file__).parent / "templates"
FAVICON = Path(__file__).parent / "static" / "favicon.svg"
STATE_JA = {"auto": "自動", "pending": "確認待ち", "accepted": "承認", "rejected": "却下"}
MATCH_JA = {"url": "URL一致", "simhash": "本文一致", "title": "見出し一致", "embedding": "埋め込み", "split": "分割"}
STATUS_JA = {"pending": "本文待ち", "ok": "本文あり", "partial": "冒頭のみ", "headline": "見出しのみ",
             "failed": "取得失敗", "deleted": "削除済み"}
ORIGIN_JA = {"auto": "自動取得", "browser": "ブラウザから送信", "manual": "手動登録", "request": "画面の操作で取得"}
REVIEW_LIMIT = 300      # 確認待ちの一覧に一度に出す件数
SEARCH_LIMIT = 500      # 検索結果に一度に出す件数（一括で分類できる件数でもある）
BULK_UNDO_KEEP = 20     # 取り消せる一括分類の数
DAYS_CHOICES = (1, 3, 7, 30, 90)
FONT_SIZES = {"small": ("小", 0.9), "normal": ("標準", 1), "large": ("大", 1.2), "xlarge": ("特大", 1.4)}   # 表示名と倍率
FONT_COOKIE = "newsinfo_font"
FONT_COOKIE_AGE = 400 * 86400          # Chrome が認める上限（秒）
MAX_CAPTURE_BYTES = 30 * 1024 * 1024   # 拡張から受け取る1件の上限（拡張側は HTML 20MB まで）
CAPTURE_FETCH_TIMEOUT = 15             # 人の操作でその場で本文を取るときの上限（秒）。拡張は 30 秒で待つのをやめる
JAPANESE = re.compile(r"[\u3005-\u30ff\u3400-\u9fff\uf900-\ufaff\uff66-\uff9f]")   # かな・カナ・漢字


class CaptureIn(BaseModel):
    """Chrome 拡張から送られる1ページ."""
    url: str
    title: str | None = None
    html: str | None = None        # なければ URL だけの登録
    heading: str | None = None     # 人が付けた見出し（クリップボードなど）。title はページのタイトル
    case_ids: list[int] = []       # 付けるテーマ・事案


class PostIn(BaseModel):
    """Chrome 拡張から送られる SNS の投稿."""
    platform: str
    author: str
    body: str
    handle: str | None = None
    url: str | None = None
    posted_at: str | None = None   # 不明なら空（届いた日時とみなす）
    case_ids: list[int] = []


def _since(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _words(s: str, keep: list[str] | None = None) -> list[str]:
    """「制裁, Russia sanctions　対ロ」→ [制裁, Russia sanctions, 対ロ].

    カンマ・読点・全角空白・改行で区切る。半角空白は、英語だけの語句では区切りにせず（Russia sanctions で1語）、
    日本語が混じるときだけ区切りにする（制裁 対ロ で2語）。keep にある語（登録済みのもの）はそのまま残す。
    """
    out: list[str] = []
    for part in re.split(r"[,、，\u3000\r\n\t]+", s or ""):
        part = re.sub(r" +", " ", part).strip()
        if not part:
            continue
        for w in [part] if not JAPANESE.search(part) or part in (keep or []) else part.split(" "):
            if w not in out:
                out.append(w)
    return out


def _safe_ret(ret: str, default: str) -> str:
    return ret if ret.startswith("/") and not ret.startswith("//") else default


def reassign(conn) -> None:
    """記事の追加・分割のあと、記事群と振り分けをその場で更新する（collect の最後と同じ）."""
    assign_stories(conn)
    tag_new_stories(conn)
    assign_cases(conn)


def create_app(cfg: Config, llm_transport: httpx.BaseTransport | None = None,
               fetch_transport: httpx.BaseTransport | None = None) -> FastAPI:
    """llm_transport・fetch_transport はテスト用（Ollama・ニュースサイトの代わりに応答する）."""
    app = FastAPI(title="newsinfo", docs_url=None, redoc_url=None, openapi_url=None)
    tpl = Jinja2Templates(directory=str(TEMPLATES))
    tz = ZoneInfo(cfg.timezone)
    password = os.environ.get("NEWSINFO_WEB_PASSWORD")
    token = (os.environ.get("NEWSINFO_CAPTURE_TOKEN") or "").strip()
    llm_cfg = LlmConfig.from_config(cfg)
    bulk_ops: dict[str, BulkDecision] = {}   # 一括分類の取り消し用。メモリに持つだけなので、再起動すると取り消せない
    connect(cfg.db_path).close()   # 起動時に一度だけスキーマの確認・移行を行う

    def fmt(ts: str | None, style: str = "md") -> str:
        if not ts:
            return "-"
        d = datetime.fromisoformat(ts).astimezone(tz)
        return d.strftime({"md": "%m/%d %H:%M", "date": "%Y-%m-%d", "full": "%Y-%m-%d %H:%M",
                           "day": "%m/%d（%a）"}[style])

    tpl.env.globals["MARKS"] = MARKS
    tpl.env.filters["dt"] = fmt
    tpl.env.globals.update(STATE_JA=STATE_JA, MATCH_JA=MATCH_JA, STATUS_JA=STATUS_JA, ORIGIN_JA=ORIGIN_JA,
                           DAYS_CHOICES=DAYS_CHOICES, TITLE_MAX=TITLE_MAX, FONT_SIZES=FONT_SIZES)

    @contextmanager
    def db():
        conn = open_db(cfg.db_path)
        try:
            yield conn
        finally:
            conn.close()

    def render(request: Request, name: str, **ctx) -> HTMLResponse:
        ctx.setdefault("msg", request.query_params.get("msg"))
        size = request.cookies.get(FONT_COOKIE)
        ctx["font_size"] = size if size in FONT_SIZES else "normal"
        url = request.url.remove_query_params(["msg", "undo"])   # 文字サイズを変えたあとに戻る先
        ctx["here"] = url.path + (f"?{url.query}" if url.query else "")
        return tpl.TemplateResponse(request, name, ctx)

    def back(url: str, msg: str | None = None) -> RedirectResponse:
        if msg:
            url += ("&" if "?" in url else "?") + urlencode({"msg": msg})
        return RedirectResponse(url, status_code=303)

    def done(request: Request, url: str, msg: str, code: int = 400):
        """操作の結果を返す。確認待ちの画面の JavaScript には JSON で、フォームには元の画面への転送で."""
        if "application/json" in request.headers.get("accept", ""):
            ok = not msg.startswith("エラー")
            return JSONResponse({"ok": ok, "msg": msg}, status_code=200 if ok else code)
        return back(url, msg)

    def with_extract(conn, rows) -> list[dict]:
        out = []
        for r in rows:
            d = dict(r)
            ex = latest_extract(conn, r["id"]) or {}
            d["summary_ja"] = ex.get("summary_ja")
            d["marks"] = marks_of(conn, r["id"])
            out.append(d)
        return out

    def quick_client():
        """人が待っている間に本文を取りに行くためのクライアント（短い時間で1回だけ）."""
        from .runner import make_client
        return make_client(replace(cfg, http={**(cfg.http or {}), "timeout": CAPTURE_FETCH_TIMEOUT, "max_retries": 0}),
                           transport=fetch_transport)

    # ---------- 認証と CSRF ----------
    def check_api(request: Request) -> tuple[int, str] | None:
        if not token:
            return 503, "サーバに NEWSINFO_CAPTURE_TOKEN が設定されていません（newsinfo.env に書いて再起動してください）"
        scheme, _, given = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not secrets.compare_digest(given.strip().encode(), token.encode()):
            return 401, "トークンが違います"
        if request.method == "POST":
            size = request.headers.get("content-length", "")
            if not size.isdigit():
                return 411, "送信データの長さがわかりません"
            if int(size) > MAX_CAPTURE_BYTES:
                return 413, "ページが大きすぎます"
        return None

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.url.path.startswith("/api/"):   # Chrome 拡張。画面の Basic 認証ではなくトークンで認証する
            err = check_api(request)
            return JSONResponse({"error": err[1]}, status_code=err[0]) if err else await call_next(request)
        if password:
            auth = request.headers.get("authorization", "")
            ok = False
            if auth.startswith("Basic "):
                try:
                    _, _, pw = base64.b64decode(auth[6:]).decode().partition(":")
                    ok = secrets.compare_digest(pw, password)
                except Exception:  # noqa: BLE001
                    ok = False
            if not ok:
                return Response("認証が必要です", status_code=401,
                                headers={"WWW-Authenticate": 'Basic realm="newsinfo"'})
        if request.method == "POST":  # 別サイトからのフォーム送信を拒否
            origin = request.headers.get("origin") or request.headers.get("referer")
            if origin and urlparse(origin).netloc != request.headers.get("host"):
                return PlainTextResponse("別のサイトからの送信は受け付けません", status_code=403)
        return await call_next(request)

    # ---------- アイコン ----------
    @app.get("/favicon.svg")
    @app.get("/favicon.ico")   # ブラウザが決め打ちで取りに来る
    def favicon():
        return Response(FAVICON.read_bytes(), media_type="image/svg+xml",
                        headers={"Cache-Control": "max-age=86400"})

    # ---------- 文字サイズ ----------
    @app.post("/font")
    def font(size: str = Form(...), ret: str = Form("/")):
        """選んだ文字サイズをブラウザの Cookie に残す（ブラウザごとの設定。DB には持たない）."""
        res = back(_safe_ret(ret, "/"))
        if size in FONT_SIZES:
            res.set_cookie(FONT_COOKIE, size, max_age=FONT_COOKIE_AGE, httponly=True, samesite="lax")
        return res

    # ---------- ホーム ----------
    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        with db() as conn:
            d1, d7 = _since(1), _since(7)
            cases = conn.execute(
                """SELECT c.*,
                     (SELECT COUNT(*) FROM case_stories cs JOIN stories s ON s.id=cs.story_id WHERE cs.case_id=c.id
                        AND cs.state IN ('auto','accepted') AND s.first_published_at >= ?) AS n1,
                     (SELECT COUNT(*) FROM case_stories cs JOIN stories s ON s.id=cs.story_id WHERE cs.case_id=c.id
                        AND cs.state IN ('auto','accepted') AND s.first_published_at >= ?) AS n7,
                     (SELECT COUNT(*) FROM case_stories cs WHERE cs.case_id=c.id AND cs.state='pending') AS np
                   FROM cases c WHERE c.enabled=1 AND c.state != 'closed'
                   ORDER BY COALESCE(c.parent_id, c.id), c.level DESC, c.id""", (d1, d7)).fetchall()
            top = conn.execute(
                """SELECT s.*, a.url, src.name AS src,
                     (SELECT GROUP_CONCAT(c.name, '・') FROM case_stories cs JOIN cases c ON c.id=cs.case_id
                       WHERE cs.story_id=s.id AND cs.state IN ('auto','accepted') AND c.kind='event') AS cnames
                   FROM stories s LEFT JOIN articles a ON a.id=s.lead_article_id
                   LEFT JOIN sources src ON src.id=a.source_id
                   WHERE s.first_published_at >= ? AND EXISTS (SELECT 1 FROM case_stories cs JOIN cases c
                     ON c.id=cs.case_id WHERE cs.story_id=s.id AND cs.state IN ('auto','accepted') AND c.kind='event')
                   ORDER BY s.n_sources DESC, s.n_articles DESC, s.first_published_at DESC LIMIT 12""",
                (d1,)).fetchall()
            n_pending = conn.execute("SELECT COUNT(DISTINCT story_id) FROM case_stories WHERE state='pending'").fetchone()[0]
            n_articles = conn.execute("SELECT COUNT(*) FROM articles WHERE first_seen_at >= ?", (d1,)).fetchone()[0]
            failing = conn.execute("SELECT * FROM feeds WHERE enabled=1 AND fail_count >= 3").fetchall()
            return render(request, "home.html", cases=cases, top=with_extract(conn, top), n_pending=n_pending,
                          n_articles=n_articles, failing=failing)

    # ---------- テーマ・事案 ----------
    def case_view(request: Request, ref: str, days: int = 7, pending: int = 0, form: dict | None = None,
                  form_msg: str | None = None):
        """form・form_msg は、入力途中のフォーム（事案を作る・キーワードを変える）を出し直すときに渡す."""
        with db() as conn:
            c = resolve_case(conn, ref)
            if not c:
                return PlainTextResponse("テーマ・事案が見つかりません", status_code=404)
            states = ("auto", "accepted", "pending") if pending else ("auto", "accepted")
            rows = conn.execute(
                f"""SELECT s.*, cs.state, cs.score, cs.reason, a.url, src.name AS src FROM case_stories cs
                    JOIN stories s ON s.id=cs.story_id LEFT JOIN articles a ON a.id=s.lead_article_id
                    LEFT JOIN sources src ON src.id=a.source_id
                    WHERE cs.case_id=? AND cs.state IN ({','.join('?' * len(states))}) AND s.last_published_at >= ?
                    ORDER BY s.first_published_at DESC LIMIT 500""", (c["id"], *states, _since(days))).fetchall()
            groups: list[tuple[str, list[dict]]] = []
            for r in with_extract(conn, rows):
                day = fmt(r["first_published_at"], "day")
                if not groups or groups[-1][0] != day:
                    groups.append((day, []))
                groups[-1][1].append(r)
            children = conn.execute("SELECT * FROM cases WHERE parent_id=? AND enabled=1 ORDER BY state, id",
                                    (c["id"],)).fetchall()
            parent = conn.execute("SELECT * FROM cases WHERE id=?", (c["parent_id"],)).fetchone() if c["parent_id"] else None
            total = conn.execute("SELECT COUNT(*) FROM case_stories WHERE case_id=? AND state != 'rejected'",
                                 (c["id"],)).fetchone()[0]
            np = conn.execute("SELECT COUNT(*) FROM case_stories WHERE case_id=? AND state='pending'",
                              (c["id"],)).fetchone()[0]
            return render(request, "case.html", c=c, defn=json.loads(c["definition"]), groups=groups, n=len(rows),
                          days=days, pending=pending, children=children, parent=parent, np=np, total=total,
                          form=form, form_msg=form_msg, can_suggest=llm_cfg is not None)

    @app.get("/c/{ref}", response_class=HTMLResponse)
    def case_page(request: Request, ref: str, days: int = 7, pending: int = 0):
        return case_view(request, ref, days, pending)

    @app.post("/c/{ref}/suggest", response_class=HTMLResponse)
    def case_suggest(request: Request, ref: str, name: str = Form(""), keywords: str = Form(""),
                     exclude: str = Form(""), days: int = Form(30)):
        """英語のキーワードの候補を欄に足して、フォームを出し直す（登録・変更はしない）."""
        with db() as conn:
            c = resolve_case(conn, ref)
            if not c:
                return PlainTextResponse("テーマ・事案が見つかりません", status_code=404)
            theme = c if c["level"] == "theme" else conn.execute(
                "SELECT * FROM cases WHERE id=?", (c["parent_id"],)).fetchone()
        old = json.loads(c["definition"]).get("keywords") or [] if c["level"] == "case" else []
        words = _words(keywords, keep=old)
        name = name.strip() if c["level"] == "theme" else c["name"]
        form = {"name": name, "keywords": keywords, "exclude": exclude, "days": days}

        def again(msg: str):
            return case_view(request, ref, form=form, form_msg=msg)

        if not llm_cfg:
            return again("エラー: LLM が未設定です（config.yaml の llm.url か環境変数 OLLAMA_URL）")
        if not name and not words:
            return again("エラー: 事案の名前か日本語のキーワードを入れてください")
        client = OllamaClient(replace(llm_cfg, timeout=min(llm_cfg.timeout, SUGGEST_TIMEOUT)), transport=llm_transport)
        try:
            # 親テーマのキーワードは、テーマに付いた記事群のほとんどに当たるので候補にしない
            found = suggest_keywords(client, name, words, theme["name"] if theme else "",
                                     json.loads(theme["definition"]).get("keywords") if theme else None)
        except httpx.TimeoutException:
            return again("エラー: Ollama の応答が時間内に返りませんでした。ほかの処理中かもしれないので、少し待ってもう一度押してください")
        except httpx.HTTPError as e:
            log.warning("英語キーワードの候補を出せませんでした: %s", e)
            return again(f"エラー: Ollama から候補を受け取れませんでした（{e}）")
        except (ValueError, AttributeError, TypeError) as e:   # JSON として読めない応答
            log.warning("英語キーワードの候補を読めませんでした: %s", e)
            return again("エラー: 候補をうまく作れませんでした。もう一度押してください")
        if not found:
            return again("新しい英語の候補はありませんでした")
        form["keywords"] = ", ".join(words + found)
        button = "作る" if c["level"] == "theme" else "変更する"
        return again(f"英語の候補を{len(found)}個足しました: {', '.join(found)}。要らないものを消してから「{button}」を押してください")

    @app.post("/c/{ref}/edit")
    def case_edit(request: Request, ref: str, keywords: str = Form(""), exclude: str = Form(""),
                  days: int = Form(30)):
        with db() as conn:
            c = resolve_case(conn, ref)
            if not c:
                return back("/", "エラー: 事案が見つかりません")
            defn = json.loads(c["definition"])
            try:
                s = update_case(conn, c["id"], _words(keywords, keep=defn.get("keywords")),
                                _words(exclude, keep=defn.get("exclude")), days)
            except ValueError as e:
                return case_view(request, ref, form={"keywords": keywords, "exclude": exclude, "days": days},
                                 form_msg=f"エラー: {e}")
            return back(f"/c/{c['id']}?days={days}&pending=1",
                        f"キーワードを変えて振り分け直しました（新しく付いたもの: 自動 {s.auto} / 確認待ち {s.pending}）")

    @app.post("/c/{ref}/new")
    def case_new(request: Request, ref: str, name: str = Form(""), keywords: str = Form(""), exclude: str = Form(""),
                 days: int = Form(30)):
        with db() as conn:
            p = resolve_case(conn, ref)
            if not p or p["level"] != "theme":
                return back("/", "エラー: 事案はテーマのページから作ります")
            form = {"name": name, "keywords": keywords, "exclude": exclude, "days": days}
            if not name.strip():
                return case_view(request, ref, form=form, form_msg="エラー: 事案の名前を入れてください")
            try:
                cid = create_case(conn, name.strip(), _words(keywords), _words(exclude), p["id"])
            except ValueError as e:
                if isinstance(e, DuplicateCase) and e.same:    # 二度押し・再送信: 作った事案をそのまま開く
                    return back(f"/c/{e.case_id}?days={days}&pending=1", f"事案「{name.strip()}」は作成済みです")
                return case_view(request, ref, form=form, form_msg=f"エラー: {e}")
            s = assign_cases(conn, case_ids=[cid], days=days)
            return back(f"/c/{cid}?days={days}&pending=1",
                        f"事案「{name.strip()}」を作りました（直近{days}日: 自動 {s.auto} / 確認待ち {s.pending}）")

    @app.post("/c/{ref}/close")
    def case_close(ref: str):
        with db() as conn:
            c = resolve_case(conn, ref)
            if not c or c["level"] == "theme":
                return back(f"/c/{ref}", "エラー: テーマは閉じられません（themes.yaml で enabled: false）")
            close_case(conn, c["id"])
            return back(f"/c/{c['id']}", f"事案「{c['name']}」を終えました。「再開する」で戻せます")

    @app.post("/c/{ref}/reopen")
    def case_reopen(ref: str):
        with db() as conn:
            c = resolve_case(conn, ref)
            if not c:
                return back("/", "エラー: 事案が見つかりません")
            try:
                s, days = reopen_case(conn, c["id"])
            except ValueError as e:
                return back(f"/c/{ref}", f"エラー: {e}")
            return back(f"/c/{c['id']}?days=30&pending=1",
                        f"事案「{c['name']}」を再開しました（直近{days}日から新しく付いたもの: 自動 {s.auto} / 確認待ち {s.pending}）")

    @app.post("/c/{ref}/delete")
    def case_delete(ref: str, created_at: str = Form("")):
        with db() as conn:
            c = resolve_case(conn, ref)
            if not c:
                return back("/", "エラー: 事案が見つかりません（既に削除されています）")
            parent = conn.execute("SELECT * FROM cases WHERE id=?", (c["parent_id"],)).fetchone()
            try:
                delete_case(conn, c["id"], created_at)
            except ValueError as e:
                return back(f"/c/{ref}", f"エラー: {e}")
            return back(f"/c/{parent['theme_key'] or parent['id']}" if parent else "/", f"事案「{c['name']}」を削除しました")

    @app.post("/decide")
    def decide_post(request: Request, case_id: list[int] = Form(...), story_id: int = Form(...),
                    accept: int = Form(...), ret: str = Form("")):
        """記事群をテーマ・事案に付ける・外す。確認待ちの画面からは、複数のテーマ・事案をまとめて受け取る."""
        with db() as conn:
            names = [r["name"] for i in case_id for r in conn.execute("SELECT name FROM cases WHERE id=?", (i,))]
            if len(names) < len(case_id):
                return done(request, "/", "エラー: テーマ・事案が見つかりません", 404)
            if not conn.execute("SELECT 1 FROM stories WHERE id=?", (story_id,)).fetchone():
                return done(request, _safe_ret(ret, "/"), f"エラー: 記事群 {story_id} が見つかりません"
                            "（破棄したか、ほかの記事群にまとめられた可能性があります。画面を読み込み直してください）", 404)
            for i in case_id:
                decide(conn, i, story_id, accept=bool(accept))
        word = "付けました" if accept else "外しました"
        return done(request, _safe_ret(ret, f"/g/{story_id}"), f"記事群 {story_id} を「{'」「'.join(names)}」に{word}"
                    if accept else f"記事群 {story_id} を「{'」「'.join(names)}」から{word}")

    @app.post("/decide/undo")
    def decide_undo(request: Request, case_id: list[int] = Form(...), story_id: int = Form(...), ret: str = Form("")):
        with db() as conn:
            ok = all([undo_decision(conn, i, story_id) for i in case_id])
        return done(request, _safe_ret(ret, "/review"), f"記事群 {story_id} を確認待ちに戻しました" if ok
                    else f"エラー: 記事群 {story_id} は確認待ちに戻せませんでした（画面を読み込み直してください）", 409)

    # ---------- 印（注目・後で読む） ----------
    @app.post("/mark")
    def mark_post(request: Request, story_id: int = Form(...), mark: str = Form(...), on: int = Form(...),
                  ret: str = Form("")):
        dest = _safe_ret(ret, f"/g/{story_id}")
        with db() as conn:
            try:
                set_mark(conn, story_id, mark, bool(on))
            except ValueError as e:
                return done(request, dest, f"エラー: {e}")
        return done(request, dest, f"「{MARKS[mark]}」を{'付けました' if on else '外しました'}")

    @app.get("/marks", response_class=HTMLResponse)
    def marks_page(request: Request, mark: str = "star"):
        if mark not in MARKS:
            mark = "star"
        with db() as conn:
            rows = with_extract(conn, conn.execute(
                """SELECT s.*, a.url, src.name AS src FROM story_marks m JOIN stories s ON s.id=m.story_id
                   LEFT JOIN articles a ON a.id=s.lead_article_id LEFT JOIN sources src ON src.id=a.source_id
                   WHERE m.mark=? ORDER BY m.created_at DESC, s.id DESC LIMIT 500""", (mark,)).fetchall())
            for r in rows:
                r["title_ja"] = title_ja(conn, r["id"], r["title"])
            counts = dict(conn.execute("SELECT mark, COUNT(*) FROM story_marks GROUP BY mark").fetchall())
            return render(request, "marks.html", rows=rows, cur=mark, counts=counts)

    # ---------- 確認待ち ----------
    @app.get("/review", response_class=HTMLResponse)
    def review_page(request: Request, case: str = "", story: int = 0):
        """story を指定すると、その記事群だけを本文の全文つきで出す（本文を取得したあと、画面の詳細を差し替えるため）."""
        with db() as conn:
            c = resolve_case(conn, case) if case else None
            state = "cs.state='pending'"
            if story:    # 開いている間に自動で付いた・承認したものも出せるように、状態は問わない
                c, where, params = None, "cs.story_id=?", [story]
            elif c:      # ほかのテーマの確認待ちにもなっている記事群は、その候補も合わせて出す
                where, params = f"{state} AND cs.case_id=?", [c["id"]]
            else:
                where, params = state, []
            # 記事群ごとに1行。候補が複数あれば、番号の小さいテーマ・事案の見出しの下に出す
            rows = conn.execute(
                f"""SELECT s.*, MIN(cs.case_id) AS case_id, a.url, src.name AS src
                    FROM case_stories cs JOIN stories s ON s.id=cs.story_id
                    LEFT JOIN articles a ON a.id=s.lead_article_id LEFT JOIN sources src ON src.id=a.source_id
                    WHERE {where} GROUP BY s.id ORDER BY MIN(cs.case_id), s.first_published_at DESC LIMIT {REVIEW_LIMIT}""",
                params).fetchall()
            total = conn.execute(f"SELECT COUNT(DISTINCT story_id) FROM case_stories cs WHERE {where}", params).fetchone()[0]
            by_case = conn.execute("""SELECT c.id, c.theme_key, c.name, COUNT(*) AS n FROM case_stories cs
                                      JOIN cases c ON c.id=cs.case_id WHERE cs.state='pending'
                                      GROUP BY c.id ORDER BY c.id""").fetchall()
            describe = Describer(conn, full=bool(story))
            items = with_extract(conn, rows)
            for r in items:
                r["title_ja"] = title_ja(conn, r["id"], r["title"])
                links = conn.execute(
                    """SELECT cs.*, c.name AS cname, c.definition FROM case_stories cs JOIN cases c ON c.id=cs.case_id
                       WHERE cs.story_id=? ORDER BY cs.case_id = ? DESC, cs.case_id""", (r["id"], r["case_id"])).fetchall()
                r["detail"] = describe(r, links) if story else describe(
                    r, [x for x in links if x["state"] == "pending"],
                    [x for x in links if x["state"] in ("auto", "accepted")])
            return render(request, "review.html", rows=items, by_case=by_case, cur=c, total=total)

    # ---------- 記事群 ----------
    @app.get("/g/{sid}", response_class=HTMLResponse)
    def group_page(request: Request, sid: int):
        with db() as conn:
            s = conn.execute("SELECT * FROM stories WHERE id=?", (sid,)).fetchone()
            if not s:
                return PlainTextResponse("記事群が見つかりません（破棄したか、ほかの記事群にまとめられた可能性があります）",
                                         status_code=404)
            links = conn.execute("""SELECT c.*, cs.state AS link_state, cs.score, cs.reason FROM case_stories cs
                                    JOIN cases c ON c.id=cs.case_id WHERE cs.story_id=? ORDER BY c.id""",
                                 (sid,)).fetchall()
            linked = {r["id"] for r in links}
            others = conn.execute("""SELECT * FROM cases WHERE enabled=1 AND state != 'closed'
                                     ORDER BY COALESCE(parent_id, id), level DESC, id""").fetchall()
            ents = conn.execute("""SELECT w.* FROM story_entities se JOIN watch_entities w ON w.id=se.entity_id
                                   WHERE se.story_id=? ORDER BY w.type, w.id""", (sid,)).fetchall()
            arts = conn.execute("""SELECT a.*, src.name AS src,
                                     (SELECT v.chars FROM article_versions v WHERE v.article_id=a.id
                                      ORDER BY v.id DESC LIMIT 1) AS chars
                                   FROM articles a LEFT JOIN sources src ON src.id=a.source_id
                                   WHERE a.story_id=? ORDER BY COALESCE(a.published_at, a.first_seen_at)""",
                                (sid,)).fetchall()
            # 見出しの変更欄で変える記事: 手で付けた見出しを使っている記事、なければ代表記事
            head = next((a for a in arts if a["id"] == (s["title_article_id"] or s["lead_article_id"])), None)
            return render(request, "group.html", s=s, head=head, links=links, others=[o for o in others if o["id"] not in linked],
                          ents=ents, ex=latest_extract(conn, sid), arts=arts,
                          marks=marks_of(conn, sid))

    @app.post("/g/{sid}/split")
    def group_split(sid: int, article_id: int = Form(...)):
        with db() as conn:
            try:
                new = split_article(conn, article_id)
            except ValueError as e:
                return back(f"/g/{sid}", f"エラー: {e}")
            tag_new_stories(conn)
            assign_cases(conn)
        return back(f"/g/{new}", f"記事 {article_id} を記事群 {sid} から外しました（以後、埋め込みでまとめ直しません）")

    # ---------- 記事の本文 ----------
    @app.get("/a/{aid}", response_class=HTMLResponse)
    def article_page(request: Request, aid: int, v: int | None = None):
        """保存した本文を表示する。v は版の番号（省略時は最新）."""
        with db() as conn:
            a = conn.execute("""SELECT a.*, src.name AS src FROM articles a LEFT JOIN sources src ON src.id=a.source_id
                                WHERE a.id=?""", (aid,)).fetchone()
            if not a:
                return PlainTextResponse("記事が見つかりません", status_code=404)
            versions = conn.execute("""SELECT id, fetched_at, origin, chars FROM article_versions
                                       WHERE article_id=? ORDER BY id DESC""", (aid,)).fetchall()
            if v is None:
                ver = latest_version(conn, aid)
            else:
                ver = conn.execute("SELECT * FROM article_versions WHERE id=? AND article_id=?", (v, aid)).fetchone()
                if not ver:
                    return PlainTextResponse("この版は見つかりません", status_code=404)
            sns = conn.execute("SELECT * FROM sns_posts WHERE article_id=?", (aid,)).fetchone()
            return render(request, "article.html", a=a, ver=ver, versions=versions, sns=sns)

    @app.post("/a/{aid}/fetch")
    def article_fetch(request: Request, aid: int, ret: str = Form("")):
        """選んだ1記事の本文を、その場で取りに行く（見出しだけの情報源でも）."""
        client = quick_client()
        try:
            with db() as conn:
                status, err = fetch_article(conn, cfg, aid, client)
        except ValueError as e:
            return done(request, "/review", f"エラー: {e}")
        finally:
            client.close()
        return done(request, _safe_ret(ret, f"/a/{aid}"), f"エラー: {fetch_error_ja(err)}" if err else
                    "本文を保存しました" + ("（冒頭だけ）" if status == "partial" else ""), 502)

    @app.post("/a/{aid}/title")
    def article_title(aid: int, title: str = Form(""), reset: int = Form(0), ret: str = Form("")):
        """見出しを手で変える。reset=1 なら元の見出しに戻す."""
        dest = _safe_ret(ret, f"/a/{aid}")
        with db() as conn:
            try:
                new = set_title(conn, aid, None if reset else title)
            except ValueError as e:
                return back(dest, f"エラー: {e}")
        return back(dest, "見出しを変えました" if new else "元の見出しにしました")

    # ---------- 破棄 ----------
    @app.get("/discarded", response_class=HTMLResponse)
    def discarded_page(request: Request):
        with db() as conn:
            total = conn.execute("SELECT COUNT(*) FROM articles WHERE discarded_at IS NOT NULL").fetchone()[0]
            return render(request, "discarded.html", rows=list_discarded(conn), total=total)

    @app.post("/discard")
    def discard_post(request: Request, story_id: int = Form(...), ret: str = Form("")):
        """記事群の記事をすべて破棄する."""
        dest = _safe_ret(ret, "/discarded")
        with db() as conn:
            try:
                n = discard_story(conn, story_id)
            except ValueError as e:
                return done(request, dest, f"エラー: {e}", 404)
        return done(request, dest, f"記事 {n} 本を破棄しました（記事群 {story_id}）。「破棄した記事」から元に戻せます")

    @app.post("/restore")
    def restore_post(request: Request, story_id: int = Form(...)):
        """記事群から最後に破棄した記事を、すべて元に戻す."""
        with db() as conn:
            n = restore_story(conn, story_id)
            if not n:
                return done(request, "/discarded", f"エラー: 記事群 {story_id} から破棄した記事はありません", 404)
            reassign(conn)
        return done(request, f"/g/{story_id}", f"記事 {n} 本を元に戻しました")

    @app.post("/a/{aid}/discard")
    def article_discard(request: Request, aid: int):
        """記事群のうち、この記事だけを破棄する."""
        with db() as conn:
            a = conn.execute("SELECT story_id FROM articles WHERE id=?", (aid,)).fetchone()
            try:
                discard_article(conn, aid)
            except ValueError as e:
                return done(request, "/discarded", f"エラー: {e}", 404)
            reassign(conn)
            left = conn.execute("SELECT 1 FROM stories WHERE id=?", (a["story_id"],)).fetchone()
        return done(request, f"/g/{a['story_id']}" if left else "/discarded",
                    f"記事 {aid} を破棄しました。「破棄した記事」から元に戻せます")

    @app.post("/a/{aid}/restore")
    def article_restore(request: Request, aid: int):
        with db() as conn:
            if not restore_articles(conn, [aid]):
                return done(request, "/discarded", f"エラー: 記事 {aid} は破棄されていません", 409)
            reassign(conn)
            sid = conn.execute("SELECT story_id FROM articles WHERE id=?", (aid,)).fetchone()[0]
        return done(request, f"/g/{sid}" if sid else f"/a/{aid}", f"記事 {aid} を元に戻しました")

    # ---------- 検索と、結果の一括分類 ----------
    @app.get("/search", response_class=HTMLResponse)
    def search(request: Request, q: str = "", days: int = 30, by: str = "", title: int = 0, undo: str = ""):
        """by は探し方（search.KINDS）。title=1 は by=title の前の書き方。undo は直前の一括操作の番号."""
        rows, total, cases, loose, hint = [], 0, [], [], {}
        by = by or ("title" if title else "")
        sq = Query(by if by in KINDS else "")
        with db() as conn:
            if q.strip():
                sq = build_query(conn, q, by)
                where = f"s.id IN (SELECT a.story_id FROM articles a WHERE {sq.where})"
                params = list(sq.params)
                if not sq.all_time:
                    where += " AND s.last_published_at >= ?"
                    params.append(_since(days))
                if sq.by in ("", "title"):
                    hint = search_hints(conn, q)
                if sq.all_time:      # 名指しした記事が記事群に入っていない（破棄した・まだ束ねていない）ときも、あることは分かるようにする
                    loose = conn.execute(f"""SELECT a.id, COALESCE(a.title_user, a.title) AS title, a.discarded_at
                                             FROM articles a WHERE {sq.where} AND a.story_id IS NULL
                                             ORDER BY a.id DESC""", sq.params).fetchall()
                total = conn.execute(f"SELECT COUNT(*) FROM stories s WHERE {where}", params).fetchone()[0]
                rows = with_extract(conn, conn.execute(
                    f"""SELECT s.*, a.url, src.name AS src FROM stories s LEFT JOIN articles a ON a.id=s.lead_article_id
                        LEFT JOIN sources src ON src.id=a.source_id
                        WHERE {where} ORDER BY s.first_published_at DESC LIMIT {SEARCH_LIMIT}""", params).fetchall())
                for r in rows:
                    r["links"] = conn.execute(
                        """SELECT c.name, cs.state FROM case_stories cs JOIN cases c ON c.id=cs.case_id
                           WHERE cs.story_id=? AND cs.state != 'rejected' ORDER BY c.id""", (r["id"],)).fetchall()
                cases = conn.execute("""SELECT id, name, parent_id FROM cases WHERE enabled=1 AND state != 'closed'
                                        ORDER BY COALESCE(parent_id, id), level DESC, id""").fetchall()
        return render(request, "search.html", rows=rows, total=total, q=q, days=days, by=sq.by, sq=sq, kinds=KINDS,
                      loose=loose, hint=hint, cases=cases, undo=undo if undo in bulk_ops else "")

    @app.post("/bulk")
    def bulk_post(case_id: str = Form(""), story_id: list[int] = Form([]), accept: int = Form(...),
                  ret: str = Form("")):
        """検索結果で選んだ記事群を、1つのテーマ・事案にまとめて付ける・外す."""
        dest = _safe_ret(ret, "/search")
        if not story_id:
            return back(dest, "エラー: 記事を選んでください")
        if not case_id.isdigit():
            return back(dest, "エラー: テーマ・事案を選んでください")
        with db() as conn:
            c = conn.execute("SELECT id, name FROM cases WHERE id=? AND enabled=1 AND state != 'closed'",
                             (int(case_id),)).fetchone()
            if not c:
                return back(dest, "エラー: テーマ・事案が見つかりません（終了・削除された可能性があります）")
            b = decide_many(conn, c["id"], story_id, accept=bool(accept))
        msg = f"{len(b.before)} 件を「{c['name']}」" + ("に付けました" if accept else "から外しました")
        if b.same:
            msg += f"。{b.same} 件は" + ("すでに承認済みです" if accept else "もともと付いていません")
        if b.missing:
            msg += f"。{b.missing} 件は破棄か統合されていて、見つかりませんでした"
        if b.before:
            key = secrets.token_hex(8)
            bulk_ops[key] = b
            while len(bulk_ops) > BULK_UNDO_KEEP:
                bulk_ops.pop(next(iter(bulk_ops)), None)
            dest += ("&" if "?" in dest else "?") + urlencode({"undo": key})
        return back(dest, msg)

    @app.post("/bulk/undo")
    def bulk_undo(undo: str = Form(""), ret: str = Form("")):
        dest = _safe_ret(ret, "/search")
        b = bulk_ops.pop(undo, None)
        if not b:
            return back(dest, "エラー: この操作はもう取り消せません")
        with db() as conn:
            n = undo_many(conn, b)
        left = len(b.before) - n
        return back(dest, f"{n} 件を元の状態に戻しました" + (f"。{left} 件は、そのあと変わったためそのままです" if left else ""))

    # ---------- 手動登録 ----------
    @app.get("/add", response_class=HTMLResponse)
    def add_page(request: Request):
        return render(request, "add.html", platforms=sorted(PLATFORMS))

    @app.post("/add/url")
    def add_url_post(url: str = Form(""), nofetch: int = Form(0)):
        fetch = not nofetch
        url = url.strip()
        if not re.match(r"https?://", url):
            return back("/add", "エラー: http:// か https:// で始まる URL を入れてください")
        from .runner import make_client
        client = make_client(cfg) if fetch else None
        try:
            with db() as conn:
                aid, status = add_url(conn, cfg, url, client=client, fetch=bool(fetch))
                reassign(conn)
                sid = conn.execute("SELECT story_id FROM articles WHERE id=?", (aid,)).fetchone()[0]
        finally:
            if client:
                client.close()
        dest = f"/g/{sid}" if sid else "/add"
        return back(dest, f"記事 {aid} を登録しました（{STATUS_JA.get(status, status)}）")

    @app.post("/add/post")
    def add_post(platform: str = Form(...), author: str = Form(""), handle: str = Form(""), url: str = Form(""),
                 posted_at: str = Form(""), body: str = Form("")):
        if not author.strip() or not body.strip():
            return back("/add", "エラー: 投稿者と本文を入れてください")
        with db() as conn:
            try:
                aid, new = add_sns_post(conn, cfg, platform=platform, author_name=author.strip(), body=body,
                                        handle=handle.strip() or None, url=url.strip() or None,
                                        posted_at=posted_at.strip() or None)
            except ValueError as e:
                return back("/add", f"エラー: {e}")
            reassign(conn)
            sid = conn.execute("SELECT story_id FROM articles WHERE id=?", (aid,)).fetchone()[0]
        return back(f"/g/{sid}" if sid else "/add", f"投稿 {aid} を{'登録' if new else '更新'}しました")

    # ---------- Chrome 拡張の受け口（構想書 4.5） ----------
    @app.get("/api/cases")
    def api_cases():
        """拡張の「テーマ・事案を選んで送る」に出す一覧（テーマの下に事案が並ぶ順）."""
        with db() as conn:
            rows = conn.execute("""SELECT id, name, level, parent_id FROM cases WHERE enabled=1 AND state != 'closed'
                                   ORDER BY COALESCE(parent_id, id), level DESC, id""").fetchall()
            return {"cases": [dict(r) for r in rows]}

    def place(conn, aid: int, case_ids: list[int]) -> dict:
        """登録した記事を記事群にまとめて振り分け、選ばれたテーマ・事案を付ける."""
        reassign(conn)
        sid = conn.execute("SELECT story_id FROM articles WHERE id=?", (aid,)).fetchone()[0]
        missing = 0
        for cid in dict.fromkeys(case_ids):
            ok = conn.execute("SELECT 1 FROM cases WHERE id=? AND enabled=1 AND state != 'closed'", (cid,)).fetchone()
            if ok and sid:
                decide(conn, cid, sid, accept=True)
            else:              # 一覧を出したあとに終了・削除された。記事の保存は取り消さない
                missing += 1
        names = [r["name"] for r in conn.execute(
            """SELECT c.name FROM case_stories cs JOIN cases c ON c.id=cs.case_id
               WHERE cs.story_id=? AND cs.state IN ('auto','accepted') ORDER BY c.id""", (sid,))]
        return {"path": f"/g/{sid}" if sid else "/", "cases": names, "missing_cases": missing}

    @app.post("/api/capture")
    def api_capture(item: CaptureIn):
        heading = " ".join((item.heading or "").split())
        if len(heading) > TITLE_MAX:     # 記事を保存する前に確かめる
            return JSONResponse({"error": f"見出しは{TITLE_MAX}字までです（{len(heading)}字）"}, status_code=400)
        client = None if item.html else quick_client()
        try:
            with db() as conn:
                try:
                    c = capture(conn, cfg, item.url, title=item.title, html=item.html, client=client)
                except ValueError as e:
                    return JSONResponse({"error": str(e)}, status_code=400)
                if heading:
                    set_title(conn, c.article_id, heading)
                placed = place(conn, c.article_id, item.case_ids)
        finally:
            if client:
                client.close()
        return {"article_id": c.article_id, "new": c.new, "saved": c.saved, "status": c.status,
                "status_ja": STATUS_JA.get(c.status, c.status), "chars": c.chars,
                "heading": heading or None, **placed}

    @app.post("/api/post")
    def api_post(item: PostIn):
        """SNS の投稿（構想書 4.6）。手動登録の貼り付けと同じ扱いにする."""
        if not item.author.strip() or not item.body.strip():
            return JSONResponse({"error": "投稿者と本文を入れてください"}, status_code=400)
        if item.url and not re.match(r"https?://[^/\s]+", item.url.strip(), re.I):
            return JSONResponse({"error": "投稿の URL は http:// か https:// で始めてください"}, status_code=400)
        with db() as conn:
            try:
                aid, new = add_sns_post(conn, cfg, platform=item.platform, author_name=item.author.strip(),
                                        body=item.body, handle=(item.handle or "").strip() or None,
                                        url=(item.url or "").strip() or None,
                                        posted_at=(item.posted_at or "").strip() or None)
            except ValueError as e:
                return JSONResponse({"error": str(e)}, status_code=400)
            return {"article_id": aid, "new": new, "chars": len(item.body.strip()), **place(conn, aid, item.case_ids)}

    # ---------- 取得状況 ----------
    @app.get("/feeds", response_class=HTMLResponse)
    def feeds(request: Request):
        with db() as conn:
            rows = conn.execute(
                """SELECT f.*, s.name,
                     (SELECT COUNT(*) FROM articles a WHERE a.feed_url=f.url AND a.first_seen_at >= ?) AS n1
                   FROM feeds f JOIN sources s ON s.id=f.source_id ORDER BY f.enabled DESC, f.source_id, f.url""",
                (_since(1),)).fetchall()
            return render(request, "feeds.html", rows=rows)

    return app


def serve(cfg: Config, host: str, port: int) -> None:
    import uvicorn
    uvicorn.run(create_app(cfg), host=host, port=port, log_level="info", proxy_headers=False)
