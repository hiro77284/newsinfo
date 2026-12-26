"""SQLite のスキーマ（Step 1: 情報源・フィード・記事・版・SNS 投稿）."""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

-- 情報源（sources.yaml から同期。未登録ドメインは auto=1 で自動登録）
CREATE TABLE IF NOT EXISTS sources (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'unknown',  -- wire / newspaper / broadcaster / gov / company / blog / sns / unknown
  lang TEXT,
  primary_src INTEGER NOT NULL DEFAULT 0,
  reliability TEXT,                      -- high / medium / low
  paywall TEXT NOT NULL DEFAULT 'none',  -- none / partial / full
  fetch_body INTEGER NOT NULL DEFAULT 1, -- 自動で本文を取りに行くか
  fetch_manual INTEGER NOT NULL DEFAULT 1, -- 画面の「本文を取得」で取りに行けるか
  interval_min INTEGER NOT NULL DEFAULT 60,
  notes TEXT,
  exclude_urls TEXT,                     -- JSON: 本文を取りに行かない URL の正規表現（動画ページなど）
  auto INTEGER NOT NULL DEFAULT 0,       -- 1 = 自動登録（未分類）
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_domains (
  domain TEXT PRIMARY KEY,
  source_id TEXT NOT NULL REFERENCES sources(id)
);

-- フィード（RSS/Atom/RDF、ニュースサイトマップ）ごとの取得状態
CREATE TABLE IF NOT EXISTS feeds (
  url TEXT PRIMARY KEY,
  source_id TEXT NOT NULL REFERENCES sources(id),
  type TEXT NOT NULL DEFAULT 'rss',      -- rss / sitemap / links
  label TEXT,
  options TEXT,                          -- JSON: links の link_pattern / date_pattern、skip_urls
  enabled INTEGER NOT NULL DEFAULT 1,
  etag TEXT,
  last_modified TEXT,
  last_attempt TEXT,
  last_success TEXT,
  last_error TEXT,
  fail_count INTEGER NOT NULL DEFAULT 0,
  last_items INTEGER
);

-- 記事（URL 1つ = 1行）
CREATE TABLE IF NOT EXISTS articles (
  id INTEGER PRIMARY KEY,
  url TEXT NOT NULL UNIQUE,              -- 正規化済み URL（SNS 投稿で URL がなければ manual:sns/<hash>）
  canonical_url TEXT,                    -- ページの <link rel=canonical>
  source_id TEXT REFERENCES sources(id),
  kind TEXT NOT NULL DEFAULT 'article',  -- article / sns_post / press_release
  lang TEXT,
  title TEXT,
  summary TEXT,                          -- フィードの説明文
  author TEXT,
  credit TEXT,                           -- 「共同」「Reuters」等の配信元クレジット
  published_at TEXT,
  origin TEXT NOT NULL,                  -- feed / sitemap / manual / browser
  feed_url TEXT,
  status TEXT NOT NULL DEFAULT 'pending',-- pending / ok / partial / headline / failed / deleted
  fetch_attempts INTEGER NOT NULL DEFAULT 0,
  fetch_error TEXT,
  first_seen_at TEXT NOT NULL,
  last_fetched_at TEXT,
  updated_at TEXT NOT NULL,
  story_id INTEGER                       -- Step 2 で使う
);
CREATE INDEX IF NOT EXISTS idx_articles_status ON articles(status);
CREATE INDEX IF NOT EXISTS idx_articles_published ON articles(published_at);
CREATE INDEX IF NOT EXISTS idx_articles_source ON articles(source_id);

-- 本文の版（内容が変わるたびに1行）
CREATE TABLE IF NOT EXISTS article_versions (
  id INTEGER PRIMARY KEY,
  article_id INTEGER NOT NULL REFERENCES articles(id),
  fetched_at TEXT NOT NULL,
  origin TEXT NOT NULL,                  -- auto / browser / manual / request（画面の操作で取得）
  body_hash TEXT NOT NULL,
  title TEXT,
  body TEXT NOT NULL,
  chars INTEGER NOT NULL,
  raw_path TEXT
);
CREATE INDEX IF NOT EXISTS idx_versions_article ON article_versions(article_id);

-- SNS 投稿の付帯情報（手動貼り付け）
CREATE TABLE IF NOT EXISTS sns_posts (
  article_id INTEGER PRIMARY KEY REFERENCES articles(id),
  platform TEXT NOT NULL,                -- x / facebook / linkedin / other
  author_name TEXT NOT NULL,
  author_handle TEXT,
  posted_at TEXT,
  image_path TEXT
);

-- 記事群: 同じ内容の記事の束（転載・改版・見出し違い）
CREATE TABLE IF NOT EXISTS stories (
  id INTEGER PRIMARY KEY,
  lead_article_id INTEGER REFERENCES articles(id),  -- 代表記事（最初に出た一次情報源の記事）
  title TEXT,
  first_published_at TEXT NOT NULL,
  last_published_at TEXT NOT NULL,
  simhash INTEGER,                       -- 本文の SimHash（64bit、符号付きで保存）
  title_key TEXT,                        -- 見出しだけの記事の照合用（正規化した見出し）
  n_articles INTEGER NOT NULL DEFAULT 1,
  n_sources INTEGER NOT NULL DEFAULT 1,
  matched_at TEXT,                       -- テーマ・事案と最後に照合した時刻
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stories_first ON stories(first_published_at);
CREATE INDEX IF NOT EXISTS idx_articles_story ON articles(story_id);

-- テーマ・事案（level: theme / case）。事案は parent_id でテーマにぶら下がる
CREATE TABLE IF NOT EXISTS cases (
  id INTEGER PRIMARY KEY,
  level TEXT NOT NULL DEFAULT 'case',    -- theme / case
  theme_key TEXT UNIQUE,                 -- themes.yaml の id（テーマのみ）
  name TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'event',    -- event（出来事を追う）/ reading（読むだけ）
  parent_id INTEGER REFERENCES cases(id),
  definition TEXT NOT NULL,              -- JSON: keywords / sources など
  fingerprint TEXT,                      -- 定義が変わったら振り分けをやり直すための指紋
  state TEXT NOT NULL DEFAULT 'active',  -- active / dormant / closed
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  last_story_at TEXT
);

CREATE TABLE IF NOT EXISTS case_stories (
  case_id INTEGER NOT NULL REFERENCES cases(id),
  story_id INTEGER NOT NULL REFERENCES stories(id),
  score REAL NOT NULL,
  reason TEXT,                           -- 当たったキーワード
  state TEXT NOT NULL,                   -- auto / pending / accepted / rejected
  created_at TEXT NOT NULL,
  decided_at TEXT,
  PRIMARY KEY (case_id, story_id)
);
CREATE INDEX IF NOT EXISTS idx_case_stories_state ON case_stories(state);

-- LLM の結果（記事群ごと）
CREATE TABLE IF NOT EXISTS llm_results (
  story_id INTEGER NOT NULL REFERENCES stories(id),
  task TEXT NOT NULL,                    -- extract / classify / title_ja
  model TEXT NOT NULL,
  prompt_version TEXT NOT NULL,
  result TEXT,                           -- JSON（失敗時は NULL）
  error TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY (story_id, task, model, prompt_version)
);

-- 人が記事群に付けた印（注目・後で読む）
CREATE TABLE IF NOT EXISTS story_marks (
  story_id INTEGER NOT NULL REFERENCES stories(id),
  mark TEXT NOT NULL,                    -- star（注目）/ later（後で読む）
  created_at TEXT NOT NULL,
  PRIMARY KEY (story_id, mark)
);

-- 注目対象台帳（watchlist.yaml から同期）と、記事群に出てくる注目対象
CREATE TABLE IF NOT EXISTS watch_entities (
  id TEXT PRIMARY KEY,                   -- country:ua / org:eu / person:zelensky など
  type TEXT NOT NULL,
  name TEXT NOT NULL,
  names TEXT NOT NULL                    -- JSON: 別名（日英）
);
CREATE TABLE IF NOT EXISTS story_entities (
  story_id INTEGER NOT NULL REFERENCES stories(id),
  entity_id TEXT NOT NULL,
  PRIMARY KEY (story_id, entity_id)
);
CREATE INDEX IF NOT EXISTS idx_story_entities_entity ON story_entities(entity_id);
"""


def connect(path: Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def open_db(path: Path) -> sqlite3.Connection:
    """既に作られた DB を開くだけ（Web 画面のリクエストごとに使う。スキーマの確認・移行はしない）."""
    conn = sqlite3.connect(Path(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """既存の DB に後から足した列を追加する."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(sources)")}
    if "exclude_urls" not in cols:
        conn.execute("ALTER TABLE sources ADD COLUMN exclude_urls TEXT")
    if "fetch_manual" not in cols:
        conn.execute("ALTER TABLE sources ADD COLUMN fetch_manual INTEGER NOT NULL DEFAULT 1")
    if "options" not in {r["name"] for r in conn.execute("PRAGMA table_info(feeds)")}:
        conn.execute("ALTER TABLE feeds ADD COLUMN options TEXT")
    if "story_match" not in {r["name"] for r in conn.execute("PRAGMA table_info(articles)")}:
        conn.execute("ALTER TABLE articles ADD COLUMN story_match TEXT")   # どの方法で記事群に入ったか
    if "embedding" not in {r["name"] for r in conn.execute("PRAGMA table_info(stories)")}:
        conn.execute("ALTER TABLE stories ADD COLUMN embedding BLOB")      # 代表記事の埋め込み（float32）
    if "title_user" not in {r["name"] for r in conn.execute("PRAGMA table_info(articles)")}:
        conn.execute("ALTER TABLE articles ADD COLUMN title_user TEXT")    # 手で付けた見出し（title は元のまま残す）
    if "title_article_id" not in {r["name"] for r in conn.execute("PRAGMA table_info(stories)")}:
        conn.execute("ALTER TABLE stories ADD COLUMN title_article_id INTEGER")  # 手で付けた見出しを記事群の見出しに使う記事
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(articles)")}
    for name, typ in (("discarded_at", "TEXT"),            # 破棄した時刻（破棄していなければ NULL）
                      ("discarded_story_id", "INTEGER"),   # 破棄する前に入っていた記事群
                      ("discarded_story", "TEXT")):        # JSON: 記事がなくなって消した記事群の控え（discard.py）
        if name not in cols:
            conn.execute(f"ALTER TABLE articles ADD COLUMN {name} {typ}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_articles_discarded ON articles(discarded_story_id)")
    # 見出しに残った文字参照（&#39; など）を戻す。直したあとは該当行がなくなるので2回目以降は何もしない
    from .util import unescape_all
    for table in ("articles", "stories"):
        for r in conn.execute(f"SELECT id, title FROM {table} WHERE title LIKE '%&%;%'").fetchall():
            t = unescape_all(r["title"])
            if t != r["title"]:
                conn.execute(f"UPDATE {table} SET title=? WHERE id=?", (t, r["id"]))
    conn.commit()
