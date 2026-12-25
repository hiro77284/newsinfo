import { callApi } from "./api.js";
import { headingFrom } from "./clipboard.js";
import { readPost, snsPlatform } from "./sns.js";

const $ = (id) => document.getElementById(id);
const buttons = [$("save"), $("send-url"), $("save-post")];
const form = $("post");

function show({ ok, warn, message, link }) {
  const box = $("result");
  box.className = "result" + (!ok ? " err" : warn ? " warn" : "");
  box.textContent = message;
  if (link) {
    const a = document.createElement("a");
    a.href = link;
    a.target = "_blank";
    a.rel = "noopener";
    a.textContent = "newsinfo で開く";
    box.append(a);
  }
  box.hidden = false;
}

async function send(button, request) {
  const label = button.textContent;
  buttons.forEach((b) => (b.disabled = true));
  button.textContent = "送信中…";
  const caseIds = [...document.querySelectorAll("#cases input:checked")].map((x) => Number(x.value));
  try {
    show(await chrome.runtime.sendMessage({ type: "send", tabId: tab.id, caseIds, ...request }));
  } catch (e) {
    show({ ok: false, message: `送信できませんでした: ${e.message}` });
  }
  button.textContent = label;
  buttons.forEach((b) => (b.disabled = false));
}

// datetime-local の欄は時差を持たないので、この PC の時刻で出し入れする
const toLocal = (iso) => {
  const d = new Date(iso);
  return new Date(d - d.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
};

// SNS のページ: 読み取った内容を欄に出し、確かめてから送る
async function showPost(platform) {
  $("page-buttons").hidden = true;
  $("url").hidden = true;
  $("title").textContent = { x: "X", facebook: "Facebook", linkedin: "LinkedIn" }[platform] + " の投稿";
  form.hidden = false;
  let post = {};
  try {
    [{ result: post }] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: readPost, args: [platform] });
  } catch (e) {
    console.warn(e);
  }
  post ??= {};
  for (const k of ["body", "author", "handle", "url"]) form.elements[k].value = post[k] ?? "";
  form.elements.posted_at.value = post.posted_at ? toLocal(post.posted_at) : "";
  const [text, warn] =
    !post.body ? ["本文を読み取れませんでした。投稿を1件だけ開くか、本文を選択してから、もう一度このボタンを押してください。下の欄に貼り付けても送れます。", true]
    : post.truncated ? ["本文が途中で省略されています。ページで「さらに表示」を押してから、もう一度このボタンを押してください。", true]
    : !post.author ? ["投稿者を読み取れませんでした。入力してから送ってください。", true]
    : post.selected ? ["選択した部分を本文にしています。", false]
    : ["読み取った内容です。直してから送ることもできます。", false];
  $("hint").textContent = text;
  $("hint").classList.toggle("warn", warn);
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    const f = Object.fromEntries(new FormData(form));
    // 欄は分までなので、直していなければ読み取った時刻をそのまま送る
    const same = post.posted_at && f.posted_at === toLocal(post.posted_at);
    f.posted_at = same ? post.posted_at : f.posted_at && new Date(f.posted_at).toISOString();
    send($("save-post"), { post: { platform, ...f } });
  });
}

// クリップボードの文字を見出しの欄に入れておく。送る前に直したり消したりできる
let clip = "";
async function fillHeading() {
  $("heading-box").hidden = false;
  let text = "";
  try {
    text = await navigator.clipboard.readText();
  } catch (e) {
    console.warn(e);     // 画像が入っているときなど
  }
  const { heading, skipped } = await headingFrom(text, tab.url);
  clip = heading;
  if (!$("heading").value) $("heading").value = heading;
  $("heading-hint").textContent = heading ? "クリップボードの文字を入れました。違うときは消すか直してください。"
    : skipped ? `クリップボードの文字は使っていません（${skipped}）。` : "";
}

const sendPage = (button, mode) => send(button, { mode, heading: $("heading").value.trim(), clip });

async function loadCases() {
  const box = $("cases");
  try {
    const { cases } = await callApi("/api/cases");
    box.className = "";
    box.textContent = cases.length ? "" : "テーマ・事案がまだありません";
    for (const c of cases) {
      const label = document.createElement("label");
      if (c.level === "case") label.className = "case";
      const input = document.createElement("input");
      input.type = "checkbox";
      input.value = c.id;
      const name = document.createElement("span");
      name.textContent = c.name;
      label.append(input, name);
      box.append(label);
    }
  } catch (e) {
    box.textContent = "一覧を読み込めませんでした";
    show({ ok: false, message: e.message });
  }
}

$("options").addEventListener("click", () => chrome.runtime.openOptionsPage());

const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
$("title").textContent = tab?.title ?? "";
$("url").textContent = tab?.url ?? "";
if (/^https?:/.test(tab?.url ?? "")) {
  $("save").addEventListener("click", (e) => sendPage(e.currentTarget, "page"));
  $("send-url").addEventListener("click", (e) => sendPage(e.currentTarget, "url"));
  const platform = snsPlatform(tab.url);
  if (platform) await showPost(platform);
  else await fillHeading();
  await loadCases();
} else {
  buttons.forEach((b) => (b.disabled = true));
  document.querySelector("fieldset").hidden = true;
  show({ ok: false, message: "このページは送れません。ニュースなどの Web ページで使ってください。" });
}
