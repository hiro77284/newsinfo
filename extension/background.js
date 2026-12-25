// 送信の本体。ポップアップを閉じても送信が続くよう、送る処理はすべてここで行う。
import { callApi, loadSettings } from "./api.js";
import { headingFrom, rememberUsed } from "./clipboard.js";
import { readPost, snsPlatform } from "./sns.js";

const MAX_HTML_CHARS = 20_000_000;
const MENU = {
  "save-page": "このページを保存",
  "send-url": "URL だけ送る",
  "choose": "テーマ・事案を選んで送る…",
};

chrome.runtime.onInstalled.addListener(async ({ reason }) => {
  await chrome.contextMenus.removeAll();
  for (const [id, title] of Object.entries(MENU)) {
    chrome.contextMenus.create({ id, title, contexts: ["page", "selection"], documentUrlPatterns: ["http://*/*", "https://*/*"] });
  }
  if (reason === "install") chrome.runtime.openOptionsPage();
});

// ページの中で動く関数。表示中の DOM をそのまま文字列にする
function readPage() {
  return {
    url: location.href,
    title: document.title,
    type: document.contentType,
    html: "<!DOCTYPE html>\n" + document.documentElement.outerHTML,
  };
}

async function readTab(tabId) {
  let page;
  try {
    [{ result: page }] = await chrome.scripting.executeScript({ target: { tabId }, func: readPage });
  } catch {
    throw new Error("このページの内容は Chrome の制限で読み取れません。「URL だけ送る」を使ってください。");
  }
  if (!page || !/html/.test(page.type)) {
    throw new Error("記事のページ（HTML）ではないので保存できません（PDF など）。「URL だけ送る」を使ってください。");
  }
  if (page.html.length > MAX_HTML_CHARS) {
    throw new Error("ページが大きすぎて保存できません。「URL だけ送る」を使ってください。");
  }
  // 途中で切れた絵文字などが残っていると、サーバが JSON として受け取れない
  return { url: page.url, title: page.title.toWellFormed(), html: page.html.toWellFormed() };
}

// 右クリックから SNS の投稿を送るとき。確認の画面が出ないので、肝心の項目が読み取れなければ送らない
async function readPostForMenu(tabId, platform) {
  let post;
  try {
    [{ result: post }] = await chrome.scripting.executeScript({ target: { tabId }, func: readPost, args: [platform] });
  } catch {
    throw new Error("このページの内容は Chrome の制限で読み取れません。");
  }
  if (!post?.body || !post.author) {
    throw new Error("投稿の本文か投稿者を読み取れませんでした。投稿を1件だけ開くか本文を選択してから、ツールバーのボタンで内容を確かめて送ってください。");
  }
  if (post.truncated) throw new Error("本文が途中で省略されています。「さらに表示」を押して全文を出してから送ってください。");
  return post;
}

async function sendPost(post, caseIds) {
  const r = await callApi("/api/post", { body: { ...post, case_ids: caseIds } });
  const lines = [`投稿を${r.new ? "保存" : "更新"}しました（${post.author}、${r.chars.toLocaleString()}字）`];
  if (!post.posted_at) lines.push("投稿日時がわからないため、今の日時で登録しました");
  const { server } = await loadSettings();
  return { ok: true, warn: r.missing_cases > 0, message: [...lines, ...caseLines(r)].join("\n"), link: server + r.path };
}

// 右クリックから送るとき。読めなければ見出しなしで送る
async function readClipboard() {
  try {
    await chrome.offscreen.createDocument({
      url: "offscreen.html", reasons: ["CLIPBOARD"], justification: "コピーした見出しを読むため",
    });
    return await chrome.runtime.sendMessage({ type: "read-clipboard" });
  } catch (e) {
    console.warn(e);
    return "";
  } finally {
    await chrome.offscreen.closeDocument().catch(() => {});
  }
}

// heading は見出しの欄の文字、clip はクリップボードから欄に入れた文字。右クリックからのときはどちらもない
async function send({ tabId, mode, caseIds = [], post, heading, clip }) {
  if (post) return sendPost(post, caseIds);
  const tab = await chrome.tabs.get(tabId);
  const platform = snsPlatform(tab.url);
  if (platform) return sendPost(await readPostForMenu(tabId, platform), caseIds);
  if (!/^https?:/.test(tab.url ?? "")) throw new Error("http:// か https:// のページだけ送れます。");
  const page = mode === "url" ? { url: tab.url, title: tab.title.toWellFormed() } : await readTab(tabId);
  if (heading === undefined) heading = clip = (await headingFrom(await readClipboard(), tab.url)).heading;
  const r = await callApi("/api/capture", { body: { ...page, heading: heading || null, case_ids: caseIds } });
  if (heading && clip) await rememberUsed(clip, tab.url);
  const { server } = await loadSettings();
  const lines = [describe(r, mode)];
  if (heading) lines.push(r.heading ? `見出し: ${r.heading}` : "見出しは付けられませんでした。サーバの newsinfo を更新してください");
  return { ok: true, warn: isWarn(r, mode) || Boolean(heading && !r.heading), message: lines.join("\n"), link: server + r.path };
}

function isWarn(r, mode) {
  return r.missing_cases > 0 || (mode === "url" ? r.status === "failed" : !r.saved || r.status !== "ok");
}

function describe(r, mode) {
  const lines = [];
  if (mode === "url") {
    lines.push(`${r.new ? "登録しました" : "登録済みの記事です"}（${r.status_ja}）`);
  } else if (!r.saved) {
    lines.push(r.chars
      ? "送られたページの本文は、保存済みの本文を置き換えませんでした（ログインが切れているか、本文を見つけられません）"
      : "登録しましたが、ページから本文を見つけられませんでした");
  } else if (r.status === "partial") {
    lines.push(`保存しましたが、本文が短く冒頭だけのようです（${r.chars.toLocaleString()}字）`);
  } else {
    lines.push(`全文を保存しました（${r.chars.toLocaleString()}字）`);
  }
  return [...lines, ...caseLines(r)].join("\n");
}

function caseLines(r) {
  const lines = [];
  if (r.cases.length) lines.push(`テーマ・事案: ${r.cases.join("、")}`);
  if (r.missing_cases) lines.push("選んだテーマ・事案の一部は、終了か削除されているため付けられませんでした");
  return lines;
}

async function mark(tabId, text, color) {
  // 送っている間にタブが閉じられることがある
  await Promise.all([
    chrome.action.setBadgeText({ tabId, text }),
    chrome.action.setBadgeBackgroundColor({ tabId, color }),
  ]).catch(() => {});
}

async function run(req) {
  await mark(req.tabId, "…", "#57606a");
  let result;
  try {
    result = await send(req);
  } catch (e) {
    result = { ok: false, message: e.message };
  }
  await mark(req.tabId, result.ok && !result.warn ? "✓" : "!", !result.ok ? "#cf222e" : result.warn ? "#bc4c00" : "#1a7f64");
  return result;
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg?.type !== "send") return false;
  run(msg).then(sendResponse);
  return true;   // 返事を後で返す
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  if (!tab?.id) return;
  if (info.menuItemId === "choose") {
    await chrome.action.openPopup();
    return;
  }
  const r = await run({ tabId: tab.id, mode: info.menuItemId === "send-url" ? "url" : "page" });
  // 右クリックからの送信は画面が出ないので、結果を通知で知らせる。押すと記事群のページを開く
  const id = r.link ? `open:${r.link}#${Date.now()}` : "";
  await chrome.notifications.create(id, {
    type: "basic",
    iconUrl: "icons/128.png",
    title: r.ok ? "newsinfo に送りました" : "newsinfo に送れませんでした",
    message: r.message,
  });
});

chrome.notifications.onClicked.addListener((id) => {
  if (id.startsWith("open:")) chrome.tabs.create({ url: id.slice(5).split("#")[0] });
  chrome.notifications.clear(id);
});
