# newsinfo

一般ニュース事案の収集・整理ツール（個人用）。企業・政治・海外情勢などの事案ごとに、関連する報道や公式発表を集め、まとめて読めるようにする。

構想と設計は [docs/01_concept_design.md](docs/01_concept_design.md) を参照。現在は **Step 2**（Step 1 の収集に加え、同じ内容の記事を「記事群」にまとめ、テーマ・事案にキーワードで振り分ける）まで。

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
| 見出しのみ (headline) | 台帳で `fetch.body: false` の情報源（ロイター、日経クロステック、Al Jazeera、The Times of Israel、毎日新聞、The New York Times）。見出し・URL・説明文だけ |
| 取得失敗 (failed) | 本文を取れなかった。`max_body_attempts` 回まで次回以降に再試行 |
| 削除済み (deleted) | 404 / 410。保存済みの版は残る |

本文は内容が変わるたびに新しい版として保存し（`newsinfo show ID --versions`）、取得した HTML の原本は `data_dir/raw/<情報源>/<年>/<月>/<日>/` に圧縮して残す。

## Step 2: 記事群とテーマ・事案

データの単位は「記事 → 記事群 → 事案 → テーマ」（構想書 3章）。

- **記事群**: 同じ内容の記事の束。URL・canonical の一致、本文の近似一致（SimHash）、見出しの一致（本文のない記事）でまとめる。代表記事は「一次情報源 → 本文あり → 早い順」で選ぶ。
- **テーマ**: 長く追う関心領域（`themes.yaml`、例は `config/themes.example.yaml`）。キーワードの点数で、自動で付ける・確認待ちにする・付けないを決める。
- **事案**: テーマの中の具体的な出来事。`newsinfo case new` で作り、親テーマに付いた記事群の中からキーワードで振り分ける。

`collect` の最後に自動で振り分けまで行う。テーマ台帳を変えると、次の `collect`（または `newsinfo assign`）で直近30日を振り分け直す（人が承認・却下したものはそのまま）。

| 操作 | コマンド |
|---|---|
| テーマ・事案の一覧 | `newsinfo case list`（テーマだけなら `newsinfo themes`） |
| テーマ・事案の最近の記事群 | `newsinfo view eu [--days 7] [--pending]` |
| 記事群の中身（記事の一覧） | `newsinfo group 番号` |
| 確認待ちを1件ずつ承認・却下 | `newsinfo review [テーマ]`（一覧だけなら `--list`） |
| 事案を作る | `newsinfo case new "対ロ制裁" --kw 制裁 --kw sanctions --theme eu` |
| 記事群を手で付ける・外す | `newsinfo case add eu 番号...` / `newsinfo case remove eu 番号...` |
| 事案を終える・再開する | `newsinfo case close 番号` / `newsinfo case reopen 番号` |
| 振り分けのやり直し | `newsinfo assign --redo eu [--days 30]` |

フィードの日時が未来（1時間より先）になっている記事は、日時を信用せず見つけた時刻で扱う（首相官邸の RDF で起きていたため）。

## Step 3: LLM 抽出・注目対象・記事群の統合・日次まとめ

secinfo と同じ Ollama（別マシン）を使う。`OLLAMA_URL`（または `config.yaml` の `llm.url`）がなければ LLM の処理は行わず、収集・振り分けはこれまでどおり動く。

- **抽出**（qwen3:8b）: テーマ・事案に付いた記事群の代表記事から、日本語の要旨・人名・組織名・地名・出来事（日付つき）・数値・未確定の点を JSON で取り出す。英語の記事も要旨は日本語。
- **注目対象台帳**（`watchlist.yaml`、例は `config/watchlist.example.yaml`）: 国・組織・人物の日英の別名を1件にまとめ、見出しと抽出した固有名詞を id（`country:ua`、`org:eu` など）に寄せる。テーマに `entities:` を書くと、その注目対象が出てくる記事群に 1つ 2点（4点まで）加わる。
- **分野の判定**（qwen3:8b、見出しと冒頭だけ）: 直近7日の全記事群に「国際政治」「経済・企業」などの分野を付ける。テーマに `categories: [国際政治]` と書くと、その分野の記事群が自動で付く。使える分野は `config/themes.example.yaml` の冒頭にある。分野の一覧や説明文（`llm.py`）を変えたときは `CLASSIFY_VERSION` を上げると、直近7日の記事群が次の `newsinfo llm` から判定し直される（1回 300 件まで。それより古い記事群は前の判定のまま）。
- **フィードの分類**: テーマに `feeds: ["nhk:国際", "bbc:World"]`（情報源 id とフィードの label）と書くと、そのフィードの記事が自動で付く。LLM が止まっていても効く。キーワードを並べきれない広いテーマはこの2つで作る（例は `config/themes.example.yaml` の末尾）。
- **埋め込み**（bge-m3）: 全記事群に作り、日英をまたいで同じ出来事の記事群をまとめる（類似度 0.88 以上かつ注目対象が重なり、2日以内）。誤ってまとめたら `newsinfo group 記事番号 --split` で外す（外した記事はまとめ直さない）。
- **日次まとめ**: テーマ・事案ごとの新しい記事群（情報源の多い順に3件、要旨つき）、確認待ちの件数、取得に失敗しているフィード。Slack とメール（`newsinfo.env` の `NEWSINFO_*`）。

| 操作 | コマンド |
|---|---|
| Ollama とモデルの確認 | `newsinfo llm --check` |
| LLM 処理を手で回す | `newsinfo llm [--limit 20]` |
| 注目対象台帳の反映・一覧 | `newsinfo watchlist sync` / `newsinfo watchlist list` |
| 台帳にないがよく出る名前 | `newsinfo watchlist unknown` |
| 日次まとめを見る・送る | `newsinfo digest [--hours 24]` / `newsinfo digest --send` |
| 通知の設定確認 | `newsinfo test-notify [--no-mail]` |

タイマーは `newsinfo-llm.timer`（毎時 20 分）と `newsinfo-digest.timer`（毎朝 7:30）。1回の抽出は既定で 100 件まで（`llm.max_items`）で、溢れた分は次の回に回る。

## Web 画面

`newsinfo web`（常駐は `newsinfo-web.service`）。既定はサーバ自身（`127.0.0.1:8766`）だけで待ち受けるので、PC から SSH のポート転送で開く。

```bash
ssh -L 8766:127.0.0.1:8766 <サーバ>
# ブラウザで http://localhost:8766/
```

LAN から直接開くときは `config.yaml` の `web.host` を `0.0.0.0` にし、`newsinfo.env` に `NEWSINFO_WEB_PASSWORD` を書く（Basic 認証）。

| 画面 | できること |
|---|---|
| ホーム | テーマ・事案ごとの件数（24時間・7日・確認待ち）、24時間の主な記事群、失敗中のフィードの数 |
| テーマ・事案 | 期間（1〜90日）で記事群を日付ごとに表示（要旨つき）、外す・承認・却下、テーマの中に事案を作る、事案のキーワードを変える、事案を終える・再開する・削除する |
| 記事群 | 付いているテーマ・事案と点数、付ける・外す、注目対象、LLM の要旨・出来事・数値・未確定、記事の一覧と分割、「本文を読む」で本文を開く、見出しを変える |
| 記事 | 保存した本文を読む（元のサイトは開かない）。本文が書き換わった記事は、前の版も選んで読める。見出しを変える |
| 確認待ち | 左に一覧、右に選択中の記事の詳細（日時、見出し、要旨、分類の理由、本文の抜粋、印）。キー操作で承認・却下（下の表） |
| 注目・後で読む | 印を付けた記事群の一覧。承認・却下したあとも残る |
| 検索 | 見出し・説明文で記事群を探す（テーマに付いていないものも） |
| 手動登録 | URL の登録（その場で本文取得）、SNS 投稿の貼り付け |
| 取得状況 | フィードごとの最終成功・失敗・24時間の件数 |

文字の大きさは、どの画面でも右上の「文字」（小・標準・大・特大）で変えられる。選んだ大きさはブラウザの Cookie に残り、次に開いたときも使われる（PC・ブラウザごとの設定。最後に選んでから400日で標準に戻る）。

見出しは、記事群か記事のページの「見出しを変える」で書き換えられる（英語の見出しを日本語にするなど）。一覧・検索・日次まとめにも変えた見出しが出る。元の見出しは残っていて、いつでも戻せる。振り分け・記事群の判定・LLM の処理には元の見出しを使うので、変えてもテーマ・事案は変わらない。記事を取り込み直しても、記事群の代表記事が入れ替わっても、変えた見出しは残る。

事案を作るとき・キーワードを変えるときは、「英語の候補を出す」を押すと、名前と日本語のキーワードから Ollama が英語のキーワードの候補を作り、欄に足す（`OLLAMA_URL` か `llm.url` があるときだけボタンが出る）。候補は自動では登録しないので、広すぎる語を消してから「作る」「変更する」を押す。キーワードはカンマで区切り、英語は `Russia sanctions` のように空白を含む語句も1つとして扱う。

### 確認待ちのキー操作

| キー | 動き |
|---|---|
| ↑ か P / ↓ か N | 上・下の記事を選ぶ |
| A / R | 承認 / 却下。その場で一覧から消え、次の記事に移る |
| U | 直前の承認・却下を取り消す（続けて押すと、さらに前のものも戻る。画面を読み込み直すまで） |
| S / D | 「注目」/「後で読む」を付ける・外す |

- 「分類の理由」には、点数、当たったキーワードと場所（見出し・本文の回数）、注目対象、フィード、分野が出る。「本文の抜粋」は、当たった語の前後を抜き出す（当たる語がなければ冒頭）。見出しだけの情報源では、フィードの説明文を使う。
- 英語の見出しには日本語訳を併記する。訳は `newsinfo llm`（毎時）が、確認待ちと印の付いた記事群について作るので、取り込んだ直後はまだ出ない。

## Chrome 拡張（表示中の記事を送る）

`extension/` は、PC の Chrome で開いている記事を newsinfo に送る自作の拡張。ログイン済みのブラウザに表示されている内容をそのまま送るので、購読中の記事も全文を保存できる（ログイン情報はサーバに置かない）。

| 操作 | 動き |
|---|---|
| ツールバーのボタン →「このページを保存」 | 表示中のページを HTML ごと送り、本文として保存する。テーマ・事案を選んでおくと、承認済みとして付ける |
| ツールバーのボタン →「URL だけ送る」 | URL と見出しだけ送る。台帳で本文を取りに行く情報源なら、サーバがその場で取得する |
| ページを右クリック →「newsinfo に送る」 | 上と同じことを右クリックから行う。結果は通知で出る（押すと記事群を開く） |

- **見出し**: 送るときにクリップボードに文字があれば、記事の見出しにする。ページの見出しをコピーしてから送ると、自動で決めた見出しの代わりに使われる。ボタンから送るときは「見出し」の欄に入るので、確かめて直せる（空にすると自動）。右クリックでは確認なしで使い、使った見出しを通知に出す。
  - 使わないもの: 300字より長い文字、URL やパスワードのような空白のない英数字だけの文字、前に別の記事を送ったときに使った見出し（コピーし忘れ対策。Chrome を閉じるまで覚える）。
  - 登録済みの記事を送ったときも見出しを付け替える。元の見出しは残り、Web 画面で戻せる。SNS の投稿には使わない。
- 送った記事は手動登録と同じく記事群にまとめ、テーマ・事案に自動で振り分ける。見出しだけ登録済みだった記事に全文が届くと、振り分けをやり直し、要旨も次の `newsinfo llm` で作り直す。
- 保存済みの全文は、冒頭だけのページ（ログインが切れているときなど）では置き換えない。
- 表示されていない部分は送れない。「続きを読む」や複数ページの記事は、開いてから送る（複数ページは「全文表示」があればそれを使う）。

### SNS の投稿（X・Facebook・LinkedIn）

SNS のページでボタンを押すと、本文・投稿者・投稿日時・URL を読み取って欄に入れるので、確かめて「この投稿を保存」を押す。手動登録の貼り付けと同じ、SNS 投稿として登録する。

- 投稿を1件だけ開いた状態（投稿の日時を押すと開く）で使う。一覧の途中で送りたいときや、一部だけ残したいときは、本文を選択してからボタンを押す。選択した部分が本文になる。
- 「さらに表示」で省略されている本文は、押して全部出してから送る。引用された投稿（X）は「［引用 @xxx］」を付けて本文に含める。
- Facebook はページに正確な投稿日時がないので空になる。空のまま送ると、送った日時で登録する。
- 右クリックの「newsinfo に送る」では、確認の欄を出さずにそのまま保存する。本文か投稿者を読み取れないときは送らない。
- 読み取れない項目が出てきたら、サイトの作りが変わった可能性がある（読み取りは `extension/sns.js`）。その間も、選択や貼り付けで送れる。

### サーバの設定（初回だけ）

1. `openssl rand -hex 32` でトークンを作り、`/etc/newsinfo/newsinfo.env` に `NEWSINFO_CAPTURE_TOKEN=作った値` を書く。
2. LAN から直接送るときは、`/etc/newsinfo/config.yaml` の `web.host` を `0.0.0.0` にし、`newsinfo.env` に `NEWSINFO_WEB_PASSWORD` も書く。SSH のポート転送で使うなら変更はいらない（送るときも転送をつないでおく）。
3. `sudo systemctl restart newsinfo-web.service`

トークンで使えるのは拡張の受け口（`/api/`）だけで、Web 画面は今までどおりパスワードで開く。

### Chrome への読み込み（初回だけ）

1. `chrome://extensions` を開き、右上の「デベロッパー モード」をオンにする。
2. 「パッケージ化されていない拡張機能を読み込む」で、このリポジトリの `extension` フォルダを選ぶ。
3. 開いた設定ページにサーバのアドレス（例 `http://192.168.x.x:8766`、SSH 転送なら `http://localhost:8766`）とトークンを入れ、「保存して接続を確認」を押す。Chrome が接続の許可を聞くので「許可」を押す。
4. ツールバーのパズルのアイコンから「newsinfo に送る」をピン留めする。

拡張のファイルを更新したときは、`chrome://extensions` でこの拡張の更新ボタン（丸い矢印）を押す。拡張が読めるのは、ボタンや右クリックで操作したときの、そのページだけ。

## サーバへの配置

secinfo と同じサーバに同居する。配置先は secinfo と分ける。

| 種類 | 場所 |
|---|---|
| プログラム | `/srv/apps/newsinfo` |
| 仮想環境 | `/envs/newsinfo` |
| 設定・台帳 | `/etc/newsinfo`（`config.yaml`、`sources.yaml`、`themes.yaml`、`watchlist.yaml`、`newsinfo.env`） |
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
- `install.sh` は既存の `/etc/newsinfo/*.yaml` を上書きしない（`themes.yaml` はなければ例をコピーする）。台帳の変更は手で反映する。
- フィードに `skip_urls`（URL の正規表現の一覧）を書くと、合う記事は見出しも含めて取り込まない（The Times of Israel のライブ速報など）。すでに取り込んだ記事は消えない。

### 初期の情報源について

`config/sources.example.yaml` に、NHK・BBC・ロイター・Al Jazeera・The Times of Israel・毎日新聞・The New York Times・首相官邸・経済産業省・日経クロステック・note（3著者とタグ「PowerPoint」）を入れている。「要確認」と書いたフィードは 2026-12 時点で提供状況を確かめられていないので、最初に `check-sources` で確かめ、× のものは URL を直すか `enabled: false` にする。

## 開発

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest
```

## この先（構想書 13章）

- Step 4: テーマ・事案を起点にした検索フィード、改版追跡、年表・食い違い（Web 画面と、購読記事を送る Chrome 拡張は先行して実装済み）
