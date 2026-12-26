"""日次まとめ: テーマ・事案ごとの新しい記事群、確認待ちの件数、取得に失敗しているフィード.

構想書 9章。テーマは件数と主な見出し（情報源の多い順）だけにとどめ、数十件のテーマ・事案でも読める長さにする。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .llm import latest_extract

TOP_PER_THEME = 3
TOP_READING = 5


def _ts(ts: str | None, tz: ZoneInfo) -> str:
    if not ts:
        return "-"
    return datetime.fromisoformat(ts).astimezone(tz).strftime("%m/%d %H:%M")


def build_digest(conn, tzname: str = "Asia/Tokyo", hours: int = 24, failure_after: int = 3) -> tuple[str, str]:
    """(件名, 本文) を返す。本文はプレーンテキスト（Slack 送信時に整形する）."""
    tz = ZoneInfo(tzname)
    now = datetime.now(timezone.utc)
    since = (now - timedelta(hours=hours)).isoformat()
    lines: list[str] = []
    total = 0
    cases = conn.execute("""SELECT * FROM cases WHERE enabled=1 AND state != 'closed'
                            ORDER BY level DESC, COALESCE(parent_id, id), id""").fetchall()
    sections = []
    for c in cases:
        rows = conn.execute(
            """SELECT s.*, a.url, src.name AS src FROM case_stories cs JOIN stories s ON s.id=cs.story_id
               LEFT JOIN articles a ON a.id=s.lead_article_id LEFT JOIN sources src ON src.id=a.source_id
               WHERE cs.case_id=? AND cs.state IN ('auto','accepted') AND s.first_published_at >= ?
               ORDER BY s.n_sources DESC, s.n_articles DESC, s.first_published_at DESC""",
            (c["id"], since)).fetchall()
        if not rows:
            continue
        total += len(rows)
        top = TOP_READING if c["kind"] == "reading" else TOP_PER_THEME
        label = ("└ " if c["parent_id"] else "") + c["name"]
        sec = [f"■ {label}（新しい記事群 {len(rows)}件）"]
        for r in rows[:top]:
            more = f"、他{r['n_articles'] - 1}本" if r["n_articles"] > 1 else ""
            sec.append(f"・{r['title'] or '(見出しなし)'}（{r['src'] or '-'}{more}）")
            ex = latest_extract(conn, r["id"])
            if ex and ex.get("summary_ja") and c["kind"] != "reading":
                sec.append(f"  {ex['summary_ja'][:160]}")
            sec.append(f"  {r['url']}")
        if len(rows) > top:
            key = c["theme_key"] or c["id"]
            sec.append(f"  …ほか {len(rows) - top}件（newsinfo view {key} --days 1）")
        sections.append("\n".join(sec))

    pend = conn.execute("SELECT COUNT(DISTINCT story_id) FROM case_stories WHERE state='pending'").fetchone()[0]
    failing = conn.execute("""SELECT f.source_id, f.label, f.fail_count, f.last_error FROM feeds f
                              WHERE f.enabled=1 AND f.fail_count >= ?""", (failure_after,)).fetchall()
    new_articles = conn.execute("SELECT COUNT(*) FROM articles WHERE first_seen_at >= ?", (since,)).fetchone()[0]

    day = now.astimezone(tz).strftime("%Y-%m-%d")
    subject = f"[newsinfo] {day} 新しい記事群 {total}件" + (f"・確認待ち {pend}件" if pend else "")
    lines.append(f"newsinfo 日次まとめ {day}（直近{hours}時間、取り込んだ記事 {new_articles}本）")
    if sections:
        lines.append("")
        lines.append("\n\n".join(sections))
    else:
        lines.append("")
        lines.append("テーマ・事案に付いた新しい記事群はありません。")
    if pend:
        lines.append("")
        lines.append(f"■ 確認待ち {pend}件（newsinfo review）")
    if failing:
        lines.append("")
        lines.append("■ 取得に失敗しているフィード")
        for f in failing:
            lines.append(f"・{f['source_id']} {f['label'] or ''}: {f['fail_count']}回連続（{(f['last_error'] or '')[:80]}）")
    return subject, "\n".join(lines)
