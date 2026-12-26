from datetime import datetime, timedelta, timezone

from newsinfo.sources import load_sources, sync_sources
from newsinfo.stories import assign_stories, hamming, simhash, title_key
from newsinfo.store import add_version, insert_article
from newsinfo.themes import (ThemeDef, assign_cases, create_case, decide, score_text, sync_themes)
from newsinfo.views import review

BODY_EU = ("欧州連合（EU）の首脳会議は12日、ロシアに対する第20弾の制裁措置で合意した。"
           "エネルギー輸出と金融取引を対象に含め、加盟国の一部が慎重だった項目も最終的に盛り込まれた。"
           "欧州委員会の委員長は会見で、ウクライナへの支援を続ける姿勢を改めて示した。") * 3
BODY_OTHER = ("福岡地検は21日、起訴か不起訴かの処分結果をホームページで公表する取り組みを全国で初めて始めた。"
              "対象は社会的な関心の高い事件に限り、被害者の意向にも配慮するとしている。") * 3


def iso(days_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).replace(microsecond=0).isoformat()


def art(conn, url, title, body=None, source="bbc", when=None, canonical=None, status=None):
    aid, _ = insert_article(conn, url=url, source_id=source, origin="feed", title=title,
                            published_at=when or iso(0.1), status=status or ("ok" if body else "headline"))
    if body:
        add_version(conn, aid, body=body, origin="auto")
    if canonical:
        conn.execute("UPDATE articles SET canonical_url=? WHERE id=?", (canonical, aid))
    conn.commit()
    return aid


def story_of(conn, aid):
    return conn.execute("SELECT story_id FROM articles WHERE id=?", (aid,)).fetchone()[0]


def setup(conn, cfg):
    sync_sources(conn, load_sources(cfg.sources_file))


def test_simhash_near_duplicate():
    a = simhash(BODY_EU)
    # 転載: 冒頭にクレジットが付き、1か所だけ言い回しが違う
    b = simhash("【ブリュッセル共同】" + BODY_EU.replace("改めて示した", "改めて強調した", 1))
    c = simhash(BODY_OTHER)
    assert hamming(a, b) <= 8
    assert hamming(a, c) > 20
    assert simhash("短い本文") is None


def test_title_key_strips_site_suffix():
    assert title_key("EU、新たな対ロ制裁で合意 | BBC News") == title_key("【速報】EU、新たな対ロ制裁で合意")


def test_assign_stories(conn, cfg):
    setup(conn, cfg)
    a1 = art(conn, "https://bbc.com/a1", "EU agrees sanctions", BODY_EU)
    a2 = art(conn, "https://example.org/copy", "EU、制裁で合意（共同）", BODY_EU.replace("12日", "12日（共同）"),
             source="wire")
    a3 = art(conn, "https://bbc.com/other", "Fukuoka prosecutors", BODY_OTHER)
    a4 = art(conn, "https://xtech.example/h1", "大手企業でランサムウエア被害が拡大、復旧のめど立たず", source="wire")
    a5 = art(conn, "https://xtech.example/h1?x=1", "大手企業でランサムウエア被害が拡大、復旧のめど立たず｜日経クロステック",
             source="wire")
    a6 = art(conn, "https://bbc.com/amp/a1", "EU agrees sanctions (AMP)", "別の本文" * 10, canonical="https://bbc.com/a1")
    pend = art(conn, "https://bbc.com/pending", "not yet", status="pending")
    st = assign_stories(conn)
    assert story_of(conn, a1) == story_of(conn, a2)          # 本文の近似一致
    assert story_of(conn, a1) == story_of(conn, a6)          # canonical の一致
    assert story_of(conn, a3) != story_of(conn, a1)
    assert story_of(conn, a4) == story_of(conn, a5)          # 見出しの一致（本文なし）
    assert story_of(conn, pend) is None                      # 本文待ちは後回し
    assert st.new_stories == 3
    s = conn.execute("SELECT * FROM stories WHERE id=?", (story_of(conn, a1),)).fetchone()
    assert s["n_articles"] == 3 and s["n_sources"] == 2
    assert s["lead_article_id"] in (a1, a6)                  # BBC（primary）が代表


def test_score_text():
    d = {"keywords": ["EU", "欧州連合"], "exclude": ["サッカー"]}
    assert score_text(d, "EU summit", "").score == 3
    assert score_text(d, "EURO 2028 news", "the EUR fell").score == 0     # 単語境界
    assert score_text(d, "", "欧州連合 欧州連合 欧州連合 欧州連合").score == 3   # 本文は1語3点まで
    assert score_text(d, "EU サッカー連盟", "").score == 0                 # 除外語が見出しに
    assert score_text({"keywords": ["ＥＵ"]}, "EU", "").score == 3          # 全角
    assert score_text({"keywords": ["sanctions"]}, "Sanctions", "").score == 3   # 大文字・小文字を区別しない


def test_uppercase_keyword_is_case_sensitive():
    """大文字だけの語は大文字のときだけ当てる（IT が代名詞の it に当たらない）."""
    d = {"keywords": ["IT", "AI"]}
    assert score_text(d, "Why it matters", "It was late. it rained. it stopped.").score == 0
    assert score_text(d, "Ai Weiwei show opens", "").score == 0
    assert score_text(d, "ITER and AIDS", "").score == 0
    assert score_text(d, "ＩＴ企業の決算", "AIを使う").hits == ["IT", "AI"]
    assert score_text({"keywords": ["Nato"]}, "NATO summit", "Nato said").score == 4   # 混在なら区別しない
    assert score_text({"keywords": ["生成AI"]}, "生成ai の活用", "").score == 3          # 日本語を含む語も区別しない
    assert score_text({"keywords": ["AI"], "exclude": ["IT"]}, "AI: why it matters", "").score == 3   # 除外語も同じ


def test_assign_cases_and_review(conn, cfg):
    setup(conn, cfg)
    themes = [
        ThemeDef(key="eu", name="EU", keywords=["EU", "欧州連合", "欧州委員会"]),
        ThemeDef(key="ukraine", name="ウクライナ戦争", keywords=["ウクライナ", "Ukraine"]),
        ThemeDef(key="pp", name="PowerPoint", kind="reading", keywords=["スライド"], sources=["note-a"]),
    ]
    sync_themes(conn, themes)
    a1 = art(conn, "https://bbc.com/a1", "EU、対ロ制裁で合意", BODY_EU)
    a2 = art(conn, "https://bbc.com/a2", "Fukuoka prosecutors", BODY_OTHER)
    a3 = art(conn, "https://bbc.com/a3", "スライドの作り方", "スライド " * 50)
    assign_stories(conn)
    st = assign_cases(conn)
    eu = conn.execute("SELECT id FROM cases WHERE theme_key='eu'").fetchone()[0]
    uk = conn.execute("SELECT id FROM cases WHERE theme_key='ukraine'").fetchone()[0]
    pp = conn.execute("SELECT id FROM cases WHERE theme_key='pp'").fetchone()[0]
    s1, s2, s3 = (story_of(conn, a) for a in (a1, a2, a3))
    state = lambda c, s: (conn.execute("SELECT state FROM case_stories WHERE case_id=? AND story_id=?",
                                       (c, s)).fetchone() or [None])[0]
    assert state(eu, s1) == "auto"
    assert state(uk, s1) == "pending"     # 本文に「ウクライナ」が3回（3点）→ 確認待ち
    assert state(eu, s2) is None
    assert state(pp, s3) is None          # 情報源の指定外
    assert st.auto >= 1 and st.pending >= 1

    # 確認待ちを対話で却下 → 振り分けし直しても却下のまま
    answers = iter(["r"])
    review(conn, "ukraine", False, input_fn=lambda _: next(answers))
    assert state(uk, s1) == "rejected"
    assign_cases(conn, case_ids=[uk], days=30)
    assert state(uk, s1) == "rejected"

    # 事案（テーマの下）: 親テーマに付いた記事群だけが対象
    cid = create_case(conn, "対ロ制裁", ["制裁"], parent_id=eu)
    assign_cases(conn, case_ids=[cid])
    assert state(cid, s1) == "auto"
    assert state(cid, s2) is None

    # 手動で外す
    decide(conn, eu, s1, accept=False)
    assert state(eu, s1) == "rejected"


def test_theme_definition_change_detected(conn):
    t = ThemeDef(key="eu", name="EU", keywords=["EU"])
    assert len(sync_themes(conn, [t])) == 1
    assert sync_themes(conn, [t]) == []
    t.keywords.append("欧州連合")
    assert len(sync_themes(conn, [t])) == 1


def test_future_date_is_dropped(conn, cfg):
    from newsinfo.runner import CollectStats, DomainThrottle, collect_feeds
    from conftest import mock_client
    setup(conn, cfg)
    future = (datetime.now(timezone.utc) + timedelta(hours=9)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    feed = f"""<?xml version="1.0"?><rss version="2.0"><channel>
      <item><title>Future item</title><link>https://www.bbc.com/news/articles/fut1</link><pubDate>{future}</pubDate></item>
      </channel></rss>""".encode()
    client, _ = mock_client({"https://feeds.bbci.co.uk/news/world/rss.xml": feed})
    collect_feeds(conn, cfg, client, DomainThrottle(0), CollectStats(), source_ids=["bbc"])
    r = conn.execute("SELECT published_at FROM articles WHERE url='https://bbc.com/news/articles/fut1'").fetchone()
    assert r["published_at"] is None


def test_themes_example_loads():
    from pathlib import Path
    from newsinfo.themes import load_themes
    defs = load_themes(Path(__file__).parent.parent / "config" / "themes.example.yaml")
    keys = {d.key for d in defs}
    assert keys == {"ukraine", "iran-israel", "eu", "language-education", "security", "immigration", "business",
                    "powerpoint"}
    pp = next(d for d in defs if d.key == "powerpoint")
    assert pp.kind == "reading" and pp.sources == ["note-tag-powerpoint"]


def test_business_theme_scores():
    """ビジネス: 分野判定で自動、判定から漏れてもキーワードが見出しにあれば確認待ち。経済全体の話は付けない."""
    from pathlib import Path
    from newsinfo.themes import load_themes, score_text
    defs = load_themes(Path(__file__).parent.parent / "config" / "themes.example.yaml")
    biz = next(d for d in defs if d.key == "business")

    def score(title, body="", cats=None):
        return score_text(biz.definition(), title, body, categories=cats).score

    assert score("老舗百貨店が若者向けの売り場に改装", cats={"経営・マーケティング"}) >= biz.auto
    assert biz.review <= score("A社とB社が経営統合で合意") < biz.auto
    assert biz.review <= score("Retailer to close stores in restructuring") < biz.auto
    assert score("日経平均が反発、円安も進む", "人手不足を示す統計も出た。", {"経済・企業"}) < biz.review
