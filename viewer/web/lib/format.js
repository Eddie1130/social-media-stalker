const tokyo = new Intl.DateTimeFormat('ja-JP', {
  timeZone: 'Asia/Tokyo', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
});
const numberFormat = new Intl.NumberFormat('zh-Hant');
const relative = new Intl.RelativeTimeFormat('zh-Hant', { numeric: 'always' });

function timeValue(value) {
  if (value == null || value === '') return NaN;
  return typeof value === 'number' && Math.abs(value) < 1e11 ? value * 1000 : new Date(value).getTime();
}

export function formatJst(value) {
  const time = timeValue(value);
  return Number.isFinite(time) ? `${tokyo.format(time)} JST` : '—';
}

export function formatNumber(value) {
  return value == null || !Number.isFinite(Number(value)) ? '—' : numberFormat.format(value);
}

export function formatRelative(value, now = Date.now()) {
  const seconds = (timeValue(value) - now) / 1000;
  if (!Number.isFinite(seconds)) return '—';
  for (const [unit, size] of [['day', 86400], ['hour', 3600], ['minute', 60], ['second', 1]]) {
    if (Math.abs(seconds) >= size || size === 1) return relative.format(Math.trunc(seconds / size), unit);
  }
}

export function jstDate(value = Date.now()) {
  return new Date(value + 9 * 3600000).toISOString().slice(0, 10);
}
