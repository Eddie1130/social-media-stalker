import { platformStatus } from './platform-status.mjs';
import { platforms } from './platform-menu.mjs';
import { load } from '../shared/error-monitor.mjs';

export function adminStatus(settings, stateDir, page = 0, now = Date.now()) {
  let readErrors = 0;
  const read = (file, fallback) => { try { return load(file, fallback); } catch { readErrors++; return fallback; } };
  const merged = {};
  for (const { key } of Object.values(platforms)) {
    const targets = {};
    for (const id of settings.allowedIds) {
      const userTargets = settings.users[id]?.[key];
      if (!userTargets) continue;
      for (const [name, sub] of Object.entries(userTargets)) {
        if (!Object.hasOwn(targets, name)) {
          const notifications = sub?.notifications
            ? Object.fromEntries(Object.entries(sub.notifications).map(([kind, pref]) => [kind, { ...pref }]))
            : undefined;
          Object.defineProperty(targets, name, {
            value: { ...sub, ...(notifications ? { notifications } : {}) },
            enumerable: true, configurable: true, writable: true,
          });
          continue;
        }
        const existing = targets[name];
        if (sub?.notifications) {
          existing.notifications ||= {};
          for (const [kind, pref] of Object.entries(sub.notifications)) {
            if (!Object.hasOwn(existing.notifications, kind)) {
              existing.notifications[kind] = { ...pref };
            } else {
              existing.notifications[kind] = {
                ...existing.notifications[kind],
                enabled: Boolean(existing.notifications[kind]?.enabled || pref?.enabled),
              };
            }
          }
        }
      }
    }
    merged[key] = targets;
  }
  const lines = [], totals = [];
  for (const [platform, config] of Object.entries(platforms)) {
    const status = platformStatus(merged, platform, stateDir, read, now, { settings, id: settings.ownerId });
    totals.push(`${config.title}：${Object.keys(status.accounts).length} 個帳號${status.pending > 0 ? ` · 待下載 ${status.pending}` : ''}`);
    for (const [name, text] of Object.entries(status.accounts)) lines.push([`${config.title} ${text.replace(/ · 🔕$/, '')}`, status.progress[name], ...(status.accountPending[name] > 0 ? [`待下載：${status.accountPending[name]}`] : [])].join('\n'));
  }
  const last = Math.max(0, Math.ceil(lines.length / 8) - 1);
  page = Math.min(Math.max(0, Number.isSafeInteger(page) ? page : 0), last);
  const button = (text, index) => ({ text, callback_data: `admin-status:${index}` });
  return {
    text: ['👑 所有監控帳號', ...totals, '', ...lines.slice(page * 8, page * 8 + 8),
      !lines.length ? '尚未新增帳號。' : `第 ${page + 1}/${last + 1} 頁`,
      '待下載為已發現的監控媒體數量，不含尚未掃描的內容及手動連結任務。',
      ...(readErrors ? ['⚠️ 部分狀態讀取失敗，數量可能不完整。'] : [])].join('\n'),
    reply_markup: { inline_keyboard: [
      ...(last ? [[...(page ? [button('上一頁', page - 1)] : []), ...(page < last ? [button('下一頁', page + 1)] : [])]] : []),
      [button('🔄 重新整理', page)], [{ text: '⬅️ 狀態', callback_data: 'status' }],
    ] },
  };
}
