#!/usr/bin/env bash
# Ubuntu 24.04 のサーバに newsinfo を入れる（再実行で更新にもなる）。secinfo と同じサーバに同居する前提。
#   sudo bash deploy/install.sh
# 配置先:
#   プログラム       /srv/apps/newsinfo   （このリポジトリの内容を同期。.git やデータは持ち込まない）
#   仮想環境         /envs/newsinfo
#   設定・台帳       /etc/newsinfo         （既存ファイルは上書きしない）
#   DB・取得した原本 /var/lib/newsinfo
# 配置先は環境変数 APP_DIR / VENV で変えられる（systemd ユニットも合わせて書き換える）。
set -euo pipefail
SRC="$(cd "$(dirname "$0")/.." && pwd)"
APP_DIR="${APP_DIR:-/srv/apps/newsinfo}"
VENV="${VENV:-/envs/newsinfo}"

apt-get install -y python3-venv rsync
id newsinfo >/dev/null 2>&1 || useradd --system --home /var/lib/newsinfo --shell /usr/sbin/nologin newsinfo
install -d -o newsinfo -g newsinfo -m 750 /var/lib/newsinfo
install -d -m 755 /etc/newsinfo "$(dirname "$APP_DIR")" "$APP_DIR" "$(dirname "$VENV")"

if [ "$SRC" != "$APP_DIR" ]; then
  rsync -a --delete --chown=root:root \
    --exclude='.git/' --exclude='*~' --exclude='.venv/' --exclude='data/' \
    --exclude='__pycache__/' --exclude='*.egg-info/' --exclude='build/' --exclude='.pytest_cache/' \
    "$SRC"/ "$APP_DIR"/
fi

[ -x "$VENV/bin/python" ] || python3 -m venv "$VENV"
"$VENV/bin/pip" install --upgrade pip
"$VENV/bin/pip" install --upgrade "$APP_DIR[web]"

[ -f /etc/newsinfo/config.yaml ] || install -m 644 "$APP_DIR/config/config.example.yaml" /etc/newsinfo/config.yaml
[ -f /etc/newsinfo/sources.yaml ] || install -m 644 "$APP_DIR/config/sources.example.yaml" /etc/newsinfo/sources.yaml
[ -f /etc/newsinfo/themes.yaml ] || install -m 644 "$APP_DIR/config/themes.example.yaml" /etc/newsinfo/themes.yaml
[ -f /etc/newsinfo/watchlist.yaml ] || install -m 644 "$APP_DIR/config/watchlist.example.yaml" /etc/newsinfo/watchlist.yaml
[ -f /etc/newsinfo/newsinfo.env ] || install -o newsinfo -g newsinfo -m 600 "$APP_DIR/deploy/newsinfo.env.example" /etc/newsinfo/newsinfo.env

for f in "$APP_DIR"/deploy/systemd/*.service "$APP_DIR"/deploy/systemd/*.timer; do
  sed "s#/envs/newsinfo#$VENV#g" "$f" > "/etc/systemd/system/$(basename "$f")"
  chmod 644 "/etc/systemd/system/$(basename "$f")"
done
systemctl daemon-reload

echo "インストール完了（プログラム: $APP_DIR、仮想環境: $VENV）。"
echo "初回のみ次の手順:"
echo "  1) 情報源の取得確認: sudo -u newsinfo $VENV/bin/newsinfo -c /etc/newsinfo/config.yaml check-sources"
echo "     取得できないフィード（×）は /etc/newsinfo/sources.yaml で enabled: false にするか URL を直す"
echo "  2) sudo -u newsinfo $VENV/bin/newsinfo -c /etc/newsinfo/config.yaml init"
echo "  3) sudo -u newsinfo $VENV/bin/newsinfo -c /etc/newsinfo/config.yaml collect"
echo "  4) sudo systemctl enable --now newsinfo-collect.timer"
echo "  5) LLM: /etc/newsinfo/newsinfo.env に OLLAMA_URL を書き、Ollama のマシンで ollama pull bge-m3"
echo "     sudo -u newsinfo $VENV/bin/newsinfo -c /etc/newsinfo/config.yaml llm --check → llm"
echo "     sudo systemctl enable --now newsinfo-llm.timer"
echo "  6) 日次まとめ: newsinfo.env に NEWSINFO_SLACK_WEBHOOK（とメール）→ test-notify → digest で中身を確認"
echo "     sudo systemctl enable --now newsinfo-digest.timer"
echo "  7) Web 画面: sudo systemctl enable --now newsinfo-web.service"
echo "     PC から ssh -L 8766:127.0.0.1:8766 <サーバ> → ブラウザで http://localhost:8766/"
echo "     （更新後は sudo systemctl restart newsinfo-web.service）"
echo "  8) Chrome 拡張（購読記事を送る）: newsinfo.env に NEWSINFO_CAPTURE_TOKEN を書いて再起動 → README の「Chrome 拡張」"
echo "sources.yaml / themes.yaml / watchlist.yaml は既存を上書きしません。リポジトリ側の台帳の変更は手で反映してください。"
grep -q '^themes_file:' /etc/newsinfo/config.yaml || echo "（注意）/etc/newsinfo/config.yaml に themes_file がありません。既定では config.yaml と同じ場所の themes.yaml を読みます"
