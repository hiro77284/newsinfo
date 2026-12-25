// SNS（X・Facebook・LinkedIn）の投稿の読み取り。
// 各サイトの作りは予告なく変わるので、読み取れなかった項目は空で返し、ポップアップで人が補えるようにする。

// 投稿として扱うページなら x / facebook / linkedin、そうでなければ null（ふつうの記事として扱う）
export function snsPlatform(url) {
  let u;
  try {
    u = new URL(url);
  } catch {
    return null;
  }
  const host = u.hostname.replace(/^(www|m|mobile|web)\./, "");
  if (host === "x.com" || host === "twitter.com") return /^\/(i|[^/]+)\/article\//.test(u.pathname) ? null : "x";
  if (host === "facebook.com") return "facebook";
  if (host === "linkedin.com" || host.endsWith(".linkedin.com")) return /^\/(pulse|newsletters|jobs|learning)\//.test(u.pathname) ? null : "linkedin";
  return null;
}

// ページの中で動く関数（外の変数や関数は使えない）。選択範囲があれば、それを本文にする
export function readPost(platform) {
  const here = new URL(location.href);
  const selection = getSelection();
  const selected = selection.toString().trim();
  const anchor = selected ? selection.getRangeAt(0).startContainer : null;
  const anchorEl = anchor && (anchor.nodeType === 1 ? anchor : anchor.parentElement);

  // 見えているとおりの文字にする。絵文字の画像は alt に、段落と改行は改行に。「さらに表示」などのボタンは除く
  function textOf(root) {
    let out = "";
    const newline = () => { if (out && !out.endsWith("\n")) out += "\n"; };
    (function walk(node, pre) {
      if (node.nodeType === 3) {
        out += pre ? node.nodeValue : node.nodeValue.replace(/\s+/g, " ");
      } else if (node.nodeType === 1) {
        if (node.tagName === "IMG") { out += node.alt; return; }
        if (node.tagName === "BR") { out += "\n"; return; }
        if (["BUTTON", "SCRIPT", "STYLE"].includes(node.tagName) || node.getAttribute("role") === "button") return;
        const style = getComputedStyle(node);
        if (style.display === "none") return;
        const block = node !== root && ["block", "flex", "grid", "list-item"].includes(style.display);
        if (block) newline();
        for (const child of node.childNodes) walk(child, style.whiteSpace.startsWith("pre"));
        if (block) newline();
      }
    })(root, false);
    return out.replace(/[ \t\u00a0]*\n[ \t]*/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
  }
  const oneLine = (el) => (el ? textOf(el).replace(/\s+/g, " ") : "");
  const hasMore = (root) => [...root.querySelectorAll('button, a, [role="button"]')]
    .some((b) => /^(…|\.\.\.)?\s*(さらに表示|もっと見る|Show more|See more)$/i.test(b.textContent.trim()));
  // X と LinkedIn の投稿番号には、投稿した時刻が入っている
  const idTime = (id, epoch) => {
    const ms = Number(BigInt(id) >> 22n) + epoch;
    return BigInt(id) > 1n << 40n && ms < Date.now() + 3600_000 ? new Date(ms).toISOString() : "";
  };

  const post = { platform, author: "", handle: "", url: "", posted_at: "", body: "", truncated: false };

  function readX() {
    const statusId = (href) => /\/status\/(\d+)/.exec(href)?.[1];
    const links = (art) => [...art.querySelectorAll('a[href*="/status/"]')];
    let art = null;
    let id = statusId(here.pathname);
    if (anchorEl) {
      // 引用された投稿は article の中の article。外側（選んだ投稿そのもの）まで上がる
      for (let a = anchorEl.closest("article"); a; a = a.parentElement.closest("article")) art = a;
      if (art) id = links(art).map((a) => statusId(a.pathname)).find(Boolean) ?? id;
    } else if (id) {
      art = [...document.querySelectorAll("article")].find((a) => links(a).some((l) => statusId(l.pathname) === id));
    }
    if (!art) return;
    const bodies = [...art.querySelectorAll('[data-testid="tweetText"], div[lang][dir="auto"]')];
    const inBody = (el) => bodies.some((b) => b.contains(el));
    // 「@アカウント名」だけの文字。本文の中のものと「返信先: @…」は除く
    const handles = [...art.querySelectorAll("a, span, div")].filter((el) =>
      !el.childElementCount && /^@\w+$/.test(el.textContent.trim()) && !inBody(el)
      && !/^(返信先|Replying to)/.test(el.closest("div")?.textContent.trim() ?? ""));
    const handle = handles[0]?.textContent.trim() ?? "";
    post.handle = handle;
    const profile = `/${handle.slice(1)}`.toLowerCase();
    const nameLink = [...art.querySelectorAll('a[href^="/"]')].find((a) =>
      a.pathname.toLowerCase() === profile && oneLine(a) && !oneLine(a).startsWith("@"));
    post.author = oneLine(nameLink) || handle.slice(1);
    if (id && handle) post.url = `https://x.com/${handle.slice(1)}/status/${id}`;
    const time = links(art).find((a) => statusId(a.pathname) === id)?.querySelector("time")?.dateTime;
    post.posted_at = time || (id ? idTime(id, 1288834974657) : "");
    // 本文ごとに、直前に出てくるアカウント名を持ち主とみなして、引用された投稿と分ける
    const parts = bodies.filter((b) => !bodies.some((o) => o !== b && o.contains(b))).map((b) => {
      const before = handles.filter((h) => h.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
      return { index: handles.indexOf(before.at(-1)), text: textOf(b) };
    });
    post.body = parts.filter((p) => p.text).map((p) =>
      p.index > 0 ? `［引用 ${handles[p.index].textContent.trim()}］\n${p.text}` : p.text).join("\n\n");
    post.truncated = hasMore(art);
  }

  function readFacebook() {
    const MESSAGE = '[data-ad-rendering-role="story_message"], [data-ad-comet-preview="message"], [data-ad-preview="message"]';
    const NAME = '[data-ad-rendering-role="profile_name"]';
    const permalink = /\/(posts|permalink|videos|reel|photos?|share|watch|story)([/.]|$)/.test(here.pathname)
      || here.searchParams.has("story_fbid") || here.searchParams.has("fbid");
    let message = null;
    let box = null;
    if (anchorEl) {
      box = anchorEl.closest(MESSAGE) ?? anchorEl;
    } else if (permalink) {
      // 一覧から投稿を開くと、一覧の上に重なって（dialog）表示される
      message = [...document.querySelectorAll('[role="dialog"]')].map((d) => d.querySelector(MESSAGE)).findLast(Boolean)
        ?? document.querySelector(MESSAGE);
      box = message;
    }
    while (box && !box.querySelector(NAME)) box = box.parentElement;
    if (message) {
      post.body = textOf(message);
      post.truncated = hasMore(message);
    }
    if (permalink) {
      for (const k of [...here.searchParams.keys()]) {
        if (!["story_fbid", "id", "fbid", "v"].includes(k)) here.searchParams.delete(k);
      }
      here.hash = "";
      post.url = here.href;
    }
    // ページ全体まで上がってしまったら、どの投稿の人かわからない
    const names = box ? [...box.querySelectorAll(NAME)] : [];
    const near = names.filter((n) => (message ?? anchorEl).compareDocumentPosition(n) & Node.DOCUMENT_POSITION_PRECEDING).at(-1);
    if (near && names.length <= 2) post.author = oneLine(near.querySelector("a")) || oneLine(near);
  }

  function readLinkedIn() {
    const URN = /(?:activity|ugcPost|share)[:-](\d{15,})/;
    const CARD = '[data-activity-urn], [data-urn*="urn:li:activity"], [data-urn*="urn:li:ugcPost"], [data-urn*="urn:li:share"]';
    const urnOf = (el) => el.dataset.activityUrn ?? el.dataset.urn ?? "";
    const pageId = URN.exec(decodeURIComponent(here.pathname))?.[1];
    let card = null;
    if (anchorEl) card = anchorEl.closest(CARD);
    else if (pageId) {
      card = [...document.querySelectorAll(CARD)].find((c) => urnOf(c).includes(pageId))
        ?? document.querySelector("main") ?? document.body;
    }
    const id = (card && URN.exec(urnOf(card))?.[1]) ?? pageId;
    if (id) {
      post.posted_at = idTime(id, 0);
      post.url = id === pageId ? here.origin + here.pathname : `https://www.linkedin.com/feed/update/urn:li:activity:${id}/`;
    }
    if (!card) return;
    const body = card.querySelector('[data-test-id="main-feed-activity-card__commentary"], .update-components-text, '
      + '.feed-shared-update-v2__description, [data-testid="expandable-text-box"]');
    if (body) post.body = textOf(body);
    const name = card.querySelector('[data-tracking-control-name="public_post_feed-actor-name"], '
      + '.update-components-actor__title span[aria-hidden="true"], .update-components-actor__name span[aria-hidden="true"], '
      + ".update-components-actor__name");
    post.author = oneLine(name);
  }

  try {
    ({ x: readX, facebook: readFacebook, linkedin: readLinkedIn })[platform]?.();
  } catch (e) {
    console.warn("newsinfo: 投稿を読み取れませんでした", e);
  }
  if (selected) {
    post.body = selected;
    post.truncated = false;
  }
  for (const k of ["author", "body"]) post[k] = post[k].toWellFormed();
  return { ...post, selected: Boolean(selected) };
}
