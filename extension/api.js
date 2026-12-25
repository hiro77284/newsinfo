// newsinfo サーバとの通信。サーバの場所とトークンは、この PC の拡張の保存領域だけに置く（同期しない）。

// サーバは URL だけの登録で本文を取りに行くことがある（最長 15 秒）。Chrome は応答が 30 秒ないと処理を打ち切る
const TIMEOUT_MS = 28000;

export async function loadSettings() {
  const { server = "", token = "" } = await chrome.storage.local.get(["server", "token"]);
  return { server, token };
}

// 「192.168.1.10:8766」「http://localhost:8766/add」などを「http://192.168.1.10:8766」の形にする
export function normalizeServer(input) {
  const s = input.trim();
  const u = new URL(/^[a-z][a-z0-9+.-]*:\/\//i.test(s) ? s : `http://${s}`);
  if (!["http:", "https:"].includes(u.protocol) || !u.hostname) throw new Error("アドレスの形が正しくありません");
  return u.origin;
}

// 許可を求める範囲。ポートは指定できないので、ホスト名まで
export function originPattern(server) {
  const u = new URL(server);
  return `${u.protocol}//${u.hostname}/*`;
}

export async function callApi(path, { settings, body } = {}) {
  const { server, token } = settings ?? (await loadSettings());
  if (!server || !token) throw new Error("サーバのアドレスとトークンが未設定です。拡張の設定を開いて入力してください。");
  if (!(await chrome.permissions.contains({ origins: [originPattern(server)] }))) {
    throw new Error("サーバへの接続が許可されていません。拡張の設定で「保存して接続を確認」を押してください。");
  }
  let res;
  try {
    res = await fetch(server + path, {
      method: body ? "POST" : "GET",
      headers: { Authorization: `Bearer ${token}`, ...(body && { "Content-Type": "application/json" }) },
      body: body && JSON.stringify(body),
      credentials: "omit",
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
  } catch (e) {
    throw new Error(
      e.name === "TimeoutError"
        ? "newsinfo から時間内に返事がありませんでした。登録は済んでいる場合があります。"
        : `newsinfo（${server}）に接続できません。サーバが動いているか、アドレスが正しいかを確かめてください。`);
  }
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    if (res.status === 404 || !data?.error) {
      throw new Error(`newsinfo がエラーを返しました（HTTP ${res.status}）。サーバの newsinfo が最新か確かめてください。`);
    }
    throw new Error(data.error);
  }
  if (!data) throw new Error("newsinfo ではないサーバが応答しました。アドレスを確かめてください。");
  return data;
}
