// クリップボードの文字を記事の見出しとして使えるかを決める。

const MAX_CHARS = 300;   // サーバの上限（stories.py の TITLE_MAX）と同じ

// { heading, skipped } を返す。見出しに使わないときは heading が空で、skipped にその理由が入る
export async function headingFrom(text, url) {
  const heading = (text ?? "").toWellFormed().replace(/\s+/g, " ").trim();
  if (!heading) return { heading: "", skipped: "" };
  // 空白のない英数字だけの文字列は、URL・パスワード・ファイル名などで、見出しではない
  if (/^[\x21-\x7e]+$/.test(heading)) return { heading: "", skipped: "空白のない英数字だけの文字" };
  if (heading.length > MAX_CHARS) return { heading: "", skipped: `${MAX_CHARS}字より長い文字` };
  const { usedClip } = await chrome.storage.session.get("usedClip");
  if (usedClip?.heading === heading && usedClip.url !== url) return { heading: "", skipped: "前に送った記事で使った見出し" };
  return { heading, skipped: "" };
}

// 使った見出しを覚えておき、コピーし直さずに別の記事を送ったときに同じ見出しが付くのを防ぐ（Chrome を閉じるまで）
export async function rememberUsed(heading, url) {
  await chrome.storage.session.set({ usedClip: { heading, url } });
}
