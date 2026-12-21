"""通知: Slack（Incoming Webhook）とメール（SMTP）. 設定は環境変数で渡す（secinfo の notify.py を流用）.

Slack の宛先（Incoming Webhook はチャンネル1つに紐づく）:
- NEWSINFO_SLACK_WEBHOOK        既定のチャンネル（日次まとめ。即時通知・異常通知も、下が未設定ならここ）
- NEWSINFO_SLACK_WEBHOOK_ALERT  任意。即時通知とシステム異常だけ別チャンネルに送りたいとき
"""
from __future__ import annotations

import logging
import os
import re
import smtplib
import ssl
from email.message import EmailMessage

import httpx

log = logging.getLogger(__name__)

# Slack は 1 メッセージ 4,000 文字を超えると表示が崩れたり切られたりするため、これ以下に分けて送る
SLACK_CHUNK = 3800
SLACK_MAX_CHUNKS = 10          # 異常に長いときの上限（超えた分は省略）

DIGEST = "digest"
ALERT = "alert"


def slack_webhook(kind: str = DIGEST) -> str | None:
    if kind == ALERT and os.environ.get("NEWSINFO_SLACK_WEBHOOK_ALERT"):
        return os.environ["NEWSINFO_SLACK_WEBHOOK_ALERT"]
    return os.environ.get("NEWSINFO_SLACK_WEBHOOK") or None


def slack_configured(kind: str = DIGEST) -> bool:
    return bool(slack_webhook(kind))


def mail_configured() -> bool:
    return all(os.environ.get(k) for k in ("NEWSINFO_SMTP_HOST", "NEWSINFO_MAIL_FROM", "NEWSINFO_MAIL_TO"))


def slack_format(text: str) -> str:
    """プレーンテキストを Slack の mrkdwn 向けに整える.

    - & < > はエスケープ（タイトルに < があるとリンク扱いされて消えるため）
    - 1行目（見出し）と「■ 」で始まる節の見出しを太字にする
    """
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    out = []
    for i, line in enumerate(text.split("\n")):
        s = line.strip()
        if s and "*" not in s and (i == 0 or s.startswith("■ ")):
            line = line.replace(s, f"*{s}*", 1)
        out.append(line)
    return "\n".join(out)


def split_message(text: str, limit: int = SLACK_CHUNK) -> list[str]:
    """節（空行）→ 行 → 文字数 の順に区切って limit 以下のかたまりに分ける."""
    pieces: list[tuple[str, str]] = []          # (本文, 前とのつなぎ)
    for b in re.split(r"\n{2,}", text.strip()):
        if len(b) <= limit:
            pieces.append((b, "\n\n"))
            continue
        for j, line in enumerate(b.split("\n")):
            sep = "\n\n" if j == 0 else "\n"
            while len(line) > limit:
                pieces.append((line[:limit], sep))
                line, sep = line[limit:], ""
            pieces.append((line, sep))
    chunks: list[str] = []
    cur = ""
    for p, sep in pieces:
        if cur and len(cur) + len(sep) + len(p) > limit:
            chunks.append(cur)
            cur = p
        else:
            cur = cur + sep + p if cur else p
    if cur:
        chunks.append(cur)
    return chunks


def send_slack(text: str, kind: str = DIGEST) -> int:
    """Slack に送る。長い本文は複数メッセージに分ける。送ったメッセージ数を返す."""
    url = slack_webhook(kind)
    if not url:
        raise RuntimeError("NEWSINFO_SLACK_WEBHOOK が未設定です")
    chunks = split_message(text)
    if len(chunks) > SLACK_MAX_CHUNKS:
        chunks = chunks[:SLACK_MAX_CHUNKS]
        chunks[-1] += "\n…（長いため以降を省略。全文はメールか `newsinfo digest` で確認）"
    total = len(chunks)
    for i, c in enumerate(chunks, 1):
        body = slack_format(c)
        if total > 1 and i > 1:
            body = f"（続き {i}/{total}）\n" + body
        r = httpx.post(url, json={"text": body, "unfurl_links": False, "unfurl_media": False}, timeout=30)
        if r.status_code >= 400:
            # Webhook の失敗理由は本文に入る（invalid_token / channel_not_found / no_text など）
            raise RuntimeError(f"Slack への送信に失敗しました（HTTP {r.status_code}: {r.text[:200]}）")
    return total


def send_mail(subject: str, body: str) -> None:
    host = os.environ["NEWSINFO_SMTP_HOST"]
    port = int(os.environ.get("NEWSINFO_SMTP_PORT", "587"))
    user = os.environ.get("NEWSINFO_SMTP_USER")
    password = os.environ.get("NEWSINFO_SMTP_PASSWORD")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ["NEWSINFO_MAIL_FROM"]
    msg["To"] = os.environ["NEWSINFO_MAIL_TO"]
    msg.set_content(body)
    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=60) as s:
            if user:
                s.login(user, password or "")
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=60) as s:
            s.starttls(context=ctx)
            if user:
                s.login(user, password or "")
            s.send_message(msg)


def send_all(subject: str, text: str, kind: str = DIGEST, mail: bool = True) -> tuple[list[str], list[str]]:
    """設定済みの宛先すべてに送る。1つ失敗しても残りは送る。(送れた宛先, エラー) を返す."""
    sent, errors = [], []
    if slack_configured(kind):
        try:
            n = send_slack(text, kind)
            sent.append(f"Slack（{n}通）")
        except Exception as e:  # noqa: BLE001
            log.error("slack: %s", e)
            errors.append(f"Slack: {e}")
    if mail and mail_configured():
        try:
            send_mail(subject, text)
            sent.append("メール")
        except Exception as e:  # noqa: BLE001
            log.error("mail: %s", e)
            errors.append(f"メール: {e}")
    return sent, errors
