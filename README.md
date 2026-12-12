# newsinfo

一般ニュース事案の収集・整理ツール（個人用）。企業・政治・海外情勢などの事案ごとに、関連する報道や公式発表を集め、まとめて読めるようにする。

構想と設計は [docs/01_concept_design.md](docs/01_concept_design.md) を参照。現在は **Step 1**（情報源台帳、フィード取得、本文抽出・保存、手動投入）まで。

## Step 1 でできること

| 機能 | コマンド |
|---|---|
| 情報源台帳（`sources.yaml`）の読み込み | `newsinfo init` / `newsinfo sources sync` |
| 台帳のフィードが取得できるかの確認 | `newsinfo check-sources [--source ID]` |
| フィード（RSS/Atom/RDF、ニュースサイトマップ）の取得と記事の登録、本文の取得 | `newsinfo collect [--source ID] [--force] [--no-body]` |
| 本文の取り直し | `newsinfo bodies [--id N]` |
| URL の手動登録（その場で本文を取得） | `newsinfo add URL` |
| ブラウザで保存した HTML を本文として登録（購読記事） | `newsinfo add URL --html 保存したページ.html` |
| SNS 投稿の貼り付け | `newsinfo post --platform x --author "表示名" [--handle @id] [--url URL] [--posted-at 日時] [--image 画像] < 本文.txt` |
| 一覧・表示・状況 | `newsinfo list [--days N] [--source ID] [--status ...]` / `newsinfo show ID [--versions]` / `newsinfo status` |
| 未分類の情報源（自動登録されたドメイン） | `newsinfo sources unknown` |

記事の状態は次のとおり。

| 状態 | 意味 |
|---|---|
| 本文待ち (pending) | 登録済みで本文をまだ取っていない |
| 本文あり (ok) | 本文を保存した |
| 冒頭のみ (partial) | 本文が短い（有料記事の冒頭だけなど）。ブラウザから全文を送ると「本文あり」になる |
| 見出しのみ (headline) | 台帳で `fetch.body: false` の情報源（ロイター、日経クロステック）。見出し・URL・説明文だけ |
| 取得失敗 (failed) | 本文を取れなかった。`max_body_attempts` 回まで次回以降に再試行 |
| 削除済み (deleted) | 404 / 410。保存済みの版は残る |

本文は内容が変わるたびに新しい版として保存し（`newsinfo show ID --versions`）、取得した HTML の原本は `data_dir/raw/<情報源>/<年>/<月>/<日>/` に圧縮して残す。

## サーバへの配置

secinfo と同じサーバに同居する。配置先は secinfo と分ける。

| 種類 | 場所 |
|---|---|
| プログラム | `/srv/apps/newsinfo` |
| 仮想環境 | `/envs/newsinfo` |
| 設定・台帳 | `/etc/newsinfo`（`config.yaml`、`sources.yaml`、`newsinfo.env`） |
| DB・取得した原本・画像 | `/var/lib/newsinfo` |
| 実行ユーザー | `newsinfo` |

```bash
sudo bash deploy/install.sh
sudo -u newsinfo /envs/newsinfo/bin/newsinfo -c /etc/newsinfo/config.yaml check-sources
sudo -u newsinfo /envs/newsinfo/bin/newsinfo -c /etc/newsinfo/config.yaml init
sudo -u newsinfo /envs/newsinfo/bin/newsinfo -c /etc/newsinfo/config.yaml collect
sudo systemctl enable --now newsinfo-collect.timer
```

- タイマーは毎時 50 分に動く（secinfo の収集と時刻をずらしている）。情報源ごとの取得間隔は `sources.yaml` の `fetch.interval` で決まり、間隔が来ていないフィードは取りに行かない。
- `install.sh` は既存の `/etc/newsinfo/*.yaml` を上書きしない。台帳の変更は手で反映する。

### 初期の情報源について

`config/sources.example.yaml` に、NHK・BBC・ロイター・首相官邸・経済産業省・日経クロステック・note（3著者とタグ「PowerPoint」）を入れている。「要確認」と書いたフィードは 2026-12 時点で提供状況を確かめられていないので、最初に `check-sources` で確かめ、× のものは URL を直すか `enabled: false` にする。

## 開発

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest
```

## この先（構想書 13章）

- Step 2: 記事 → 話（同一記事の判定）、テーマ（ウクライナ戦争・EU など）の登録とキーワードでの振り分け
- Step 3: LLM（Ollama qwen3:8b）による固有名詞・出来事の抽出、注目対象台帳、埋め込み、日次まとめ
- Step 4: テーマ・事案を起点にした検索フィード、改版追跡、年表・食い違い、Web 画面、購読記事を送る Chrome 拡張
