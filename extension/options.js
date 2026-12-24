import { callApi, loadSettings, normalizeServer, originPattern } from "./api.js";

const $ = (id) => document.getElementById(id);

function show(ok, message) {
  $("result").className = "result" + (ok ? "" : " err");
  $("result").textContent = message;
  $("result").hidden = false;
}

$("form").addEventListener("submit", async (e) => {
  e.preventDefault();
  let server;
  try {
    server = normalizeServer($("server").value);
  } catch {
    return show(false, "アドレスの形が正しくありません。例: http://192.168.x.x:8766");
  }
  // 許可の確認は、ボタンを押した直後（ほかの待ちを挟む前）でないと Chrome が出してくれない
  const granted = await chrome.permissions.request({ origins: [originPattern(server)] });
  if (!granted) return show(false, "接続が許可されなかったので、保存していません。");
  const old = await loadSettings();
  const settings = { server, token: $("token").value.trim() };
  await chrome.storage.local.set(settings);
  $("server").value = server;
  if (old.server && originPattern(old.server) !== originPattern(server)) {
    await chrome.permissions.remove({ origins: [originPattern(old.server)] });   // 使わなくなったサーバの許可は返す
  }
  $("submit").disabled = true;
  try {
    const { cases } = await callApi("/api/cases", { settings });
    show(true, `接続できました（テーマ・事案 ${cases.length} 件）。記事のページで拡張のボタンを押すと送れます。`);
  } catch (err) {
    show(false, `設定は保存しましたが、接続を確認できませんでした。\n${err.message}`);
  }
  $("submit").disabled = false;
});

const s = await loadSettings();
$("server").value = s.server;
$("token").value = s.token;
