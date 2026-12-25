// 右クリックからの送信では画面が出ないので、見えないこのページに貼り付けてクリップボードの文字を読む
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg?.type !== "read-clipboard") return;
  const box = document.getElementById("paste");
  box.value = "";
  box.focus();
  document.execCommand("paste");
  sendResponse(box.value);
  box.value = "";
});
