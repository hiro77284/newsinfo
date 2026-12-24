import { callApi } from "./api.js";

const $ = (id) => document.getElementById(id);
const buttons = [$("save"), $("send-url")];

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

async function send(tabId, mode, button) {
  const label = button.textContent;
  buttons.forEach((b) => (b.disabled = true));
  button.textContent = "送信中…";
  const caseIds = [...document.querySelectorAll("#cases input:checked")].map((x) => Number(x.value));
  try {
    show(await chrome.runtime.sendMessage({ type: "send", tabId, mode, caseIds }));
  } catch (e) {
    show({ ok: false, message: `送信できませんでした: ${e.message}` });
  }
  button.textContent = label;
  buttons.forEach((b) => (b.disabled = false));
}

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
  $("save").addEventListener("click", (e) => send(tab.id, "page", e.currentTarget));
  $("send-url").addEventListener("click", (e) => send(tab.id, "url", e.currentTarget));
  await loadCases();
} else {
  buttons.forEach((b) => (b.disabled = true));
  document.querySelector("fieldset").hidden = true;
  show({ ok: false, message: "このページは送れません。ニュースなどの Web ページで使ってください。" });
}
