export const TELEGRAM_CAPTION_LIMIT = 1024;
export const TELEGRAM_MESSAGE_LIMIT = 4000;

export function textChunks(text, limit = TELEGRAM_MESSAGE_LIMIT) {
  const value = String(text || '');
  const chunks = [];
  for (let start = 0; start < value.length;) {
    let end = Math.min(value.length, start + limit);
    // Avoid splitting a UTF-16 surrogate pair between Telegram messages.
    if (end < value.length && /[\uD800-\uDBFF]/.test(value[end - 1])) end--;
    chunks.push(value.slice(start, end));
    start = end;
  }
  return chunks;
}

export function splitCaption(text, limit = TELEGRAM_CAPTION_LIMIT) {
  const value = String(text || '');
  if (!value) return { caption: '', tail: [] };
  let end = Math.min(value.length, limit);
  if (end < value.length && /[\uD800-\uDBFF]/.test(value[end - 1])) end--;
  const caption = value.slice(0, end);
  const rest = value.slice(end);
  return { caption, tail: rest ? textChunks(rest) : [] };
}
