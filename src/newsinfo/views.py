"""CLI の表示: テーマ・事案の一覧、テーマ・事案のページ、確認待ちの処理."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone

from .themes import decide, resolve_case

STATE_JA = {"auto": "自動", "pending": "確認待ち", "accepted": "承認", "rejected": "却下"}


def list_cases(conn, local, themes_only: bool = False) -> int:
    q = """SELECT c.*,
             (SELECT COUNT(*) FROM case_stories cs WHERE cs.case_id=c.id AND cs.state IN ('auto','accepted')) AS n,
             (SELECT COUNT(*) FROM case_stories cs WHERE cs.case_id=c.id AND cs.state='pending') AS np
           FROM cases c WHERE c.enabled=1 """
    if themes_only:
        q += "AND c.level='theme' "
    q += "ORDER BY COALESCE(c.parent_id, c.id), c.level DESC, c.id"
    rows = conn.execute(q).fetchall()
    if not rows:
        print("テーマ・事案はありません（themes.yaml を置いて newsinfo themes sync）")
    for c in rows:
        key = c["theme_key"] or str(c["id"])
        indent = "  └ " if c["parent_id"] else ""
        kind = "（読むだけ）" if c["kind"] == "reading" else ""
        closed = "（終了）" if c["state"] == "closed" else ""
        pend = f" / 確認待ち {c['np']}件" if c["np"] else ""
        print(f"{c['id']:>4} {indent}{c['name']}{kind}{closed}  [{key}]  記事群 {c['n']}件{pend}  最新 {local(c['last_story_at'])}")
    return 0


def view_case(conn, ref: str, days: int, pending: bool, local) -> int:
    c = resolve_case(conn, ref)
    if not c:
        print("テーマ・事案が見つかりません", file=sys.stderr)
        return 1
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    states = ("auto", "accepted", "pending") if pending else ("auto", "accepted")
    print(f"# {c['name']}（{'テーマ' if c['level'] == 'theme' else '事案'} {c['id']}）　直近 {days} 日")
    children = conn.execute("SELECT id, name, state FROM cases WHERE parent_id=? AND enabled=1", (c["id"],)).fetchall()
    if children:
        print("配下の事案: " + "、".join(f"[{x['id']}] {x['name']}" + ("（終了）" if x["state"] == "closed" else "")
                                     for x in children))
    rows = conn.execute(
        f"""SELECT s.*, cs.state, cs.score, cs.reason, a.url, src.name AS src FROM case_stories cs
            JOIN stories s ON s.id=cs.story_id LEFT JOIN articles a ON a.id=s.lead_article_id
            LEFT JOIN sources src ON src.id=a.source_id
            WHERE cs.case_id=? AND cs.state IN ({','.join('?' * len(states))}) AND s.last_published_at >= ?
            ORDER BY s.first_published_at DESC""", (c["id"], *states, since)).fetchall()
    if not rows:
        print("（該当する記事群はありません）")
    day = None
    from .llm import latest_extract
    for r in rows:
        d = local(r["first_published_at"])[:5]
        if d != day:
            day = d
            print(f"\n## {d}")
        more = f"　他 {r['n_articles'] - 1} 本" if r["n_articles"] > 1 else ""
        flag = "【確認待ち】" if r["state"] == "pending" else ""
        print(f"  [{r['id']}] {flag}{r['title'] or '(見出しなし)'}　（{r['src'] or '-'}{more}）")
        ex = latest_extract(conn, r["id"])
        if ex and ex.get("summary_ja") and c["kind"] != "reading":
            print(f"        {ex['summary_ja']}")
        print(f"        {r['url']}")
    return 0


def show_story(conn, story_id: int, local) -> int:
    st = conn.execute("SELECT * FROM stories WHERE id=?", (story_id,)).fetchone()
    if not st:
        print("見つかりません", file=sys.stderr)
        return 1
    print(f"# 記事群 {st['id']}: {st['title']}")
    print(f"期間: {local(st['first_published_at'])} 〜 {local(st['last_published_at'])}　"
          f"記事 {st['n_articles']}本 / 情報源 {st['n_sources']}")
    for r in conn.execute("""SELECT c.id, c.name, cs.state, cs.score, cs.reason FROM case_stories cs
                             JOIN cases c ON c.id=cs.case_id WHERE cs.story_id=? AND cs.state != 'rejected'""",
                          (st["id"],)):
        print(f"  テーマ・事案: [{r['id']}] {r['name']}（{STATE_JA[r['state']]}、{r['score']:.0f}点: {r['reason']}）")
    from .llm import latest_extract
    ents = [r["name"] for r in conn.execute("""SELECT w.name FROM story_entities se JOIN watch_entities w
                                               ON w.id=se.entity_id WHERE se.story_id=?""", (st["id"],))]
    if ents:
        print(f"注目対象: {'、'.join(ents)}")
    ex = latest_extract(conn, st["id"])
    if ex:
        if ex.get("summary_ja"):
            print(f"要旨: {ex['summary_ja']}")
        for e in ex.get("events") or []:
            print(f"  出来事: {e.get('date') or '日付不明'} {e.get('text')}")
        for x in ex.get("numbers") or []:
            print(f"  数値: {x.get('item')} = {x.get('value')}")
        for u in ex.get("uncertain") or []:
            print(f"  未確定: {u}")
    print("記事:")
    for a in conn.execute("""SELECT a.*, s.name AS src FROM articles a LEFT JOIN sources s ON s.id=a.source_id
                             WHERE a.story_id=? ORDER BY COALESCE(a.published_at, a.first_seen_at)""", (st["id"],)):
        mark = "★" if a["id"] == st["lead_article_id"] else "・"
        how = {"url": "URL一致", "simhash": "本文一致", "title": "見出し一致", "embedding": "埋め込み",
               "split": "分割"}.get(a["story_match"] or "", "")
        print(f"  {mark}{a['id']:>6} {local(a['published_at'] or a['first_seen_at'])} "
              f"{(a['src'] or a['source_id'] or '-')[:16]:<16} {a['title_user'] or a['title'] or ''}{f'  ［{how}］' if how else ''}")
        print(f"           {a['url']}")
    return 0


def review(conn, ref: str | None, list_only: bool, input_fn=input) -> int:
    where, params = "", []
    if ref:
        c = resolve_case(conn, ref)
        if not c:
            print("テーマ・事案が見つかりません", file=sys.stderr)
            return 1
        where, params = "AND cs.case_id=?", [c["id"]]
    rows = conn.execute(
        f"""SELECT cs.*, c.name AS cname, s.title, s.n_articles, a.url, a.summary, src.name AS src
            FROM case_stories cs JOIN cases c ON c.id=cs.case_id JOIN stories s ON s.id=cs.story_id
            LEFT JOIN articles a ON a.id=s.lead_article_id LEFT JOIN sources src ON src.id=a.source_id
            WHERE cs.state='pending' {where} ORDER BY cs.case_id, s.first_published_at DESC""", params).fetchall()
    if not rows:
        print("確認待ちはありません")
        return 0
    print(f"確認待ち {len(rows)} 件")
    for i, r in enumerate(rows, 1):
        print(f"\n[{i}/{len(rows)}] {r['cname']} ← 記事群 {r['story_id']}（{r['score']:.0f}点: {r['reason']}）")
        print(f"  {r['title']}　（{r['src'] or '-'}、{r['n_articles']}本）")
        print(f"  {r['url']}")
        if r["summary"]:
            print(f"  {r['summary'][:150]}")
        if list_only:
            continue
        while True:
            try:
                ans = input_fn("  承認 a / 却下 r / 保留 s / 終了 q > ").strip().lower()
            except EOFError:
                return 0
            if ans in ("a", "r"):
                decide(conn, r["case_id"], r["story_id"], accept=(ans == "a"))
                break
            if ans in ("s", ""):
                break
            if ans == "q":
                return 0
    return 0
