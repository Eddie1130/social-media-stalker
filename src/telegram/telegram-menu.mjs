import { platformMenu } from './platform-menu.mjs';
import { archiveHistoryScope } from './platform-status.mjs';
import { tikTokLinkPattern, parseTikTokLink } from '../tiktok/tiktok-links.mjs';
import { tikTokCallback, tikTokMessage } from '../tiktok/tiktok-menu.mjs';
import { instagramLinks } from '../instagram/instagram-links.mjs';
import { kinds, validUsername, userTarget, put } from './telegram-settings.mjs';
import { subscription } from './telegram-settings.mjs';
import { xCallback, xMessage, xLinkPattern, hasInstagramLinks, combinePanels } from '../x/x-menu.mjs';
import { exportCallback } from '../shared/archive-export.mjs';

const labels = { story: 'Story', post: '貼文', highlight: '精選' };
const button = (text, callback_data) => ({ text, callback_data });
const panel = (text, rows) => ({ text, reply_markup: { inline_keyboard: rows } });
const back = [button('⬅️ 主選單', 'menu')];
export function mainMenu() {
  return panel('Instagram／X／TikTok 監看設定\n直接傳送支援的內容連結即可下載。', [
    [button('📷 Instagram', 'ig:menu'), button('𝕏 X / Twitter', 'x:menu')],
    [button('🎬 TikTok', 'tt:menu')],
    [button('🔔 通知', 'notifications'), button('📊 狀態', 'status')],
  ]);
}
function notificationMenu(user) {
  return panel('🔔 我的全域通知設定\n只影響你的 Telegram；各帳號細項設定會保留，本機下載持續進行。\n異常仍會通知，恢復後自動清除。', [
    [button(`媒體通知：${user.mediaNotifications === false ? '🔕 關閉' : '✅ 開啟'}`, `media:${user.mediaNotifications === false ? 1 : 0}`)],
    [button(`每日摘要：${user.daily ? '✅ 開啟' : '🔕 關閉'}`, `daily:${user.daily ? 0 : 1}`)], back,
  ]);
}

function viewerMenu(settings) {
  const enabled = settings.viewer?.enabled === true;
  return panel(`🌐 Archive Viewer 控制\n目前狀態：${enabled ? '✅ 開啟' : '⛔ 關閉'}\n關閉時所有頁面、API 與媒體請求都會拒絕存取。`, [
    [button(enabled ? '✅ 開啟（目前）' : '✅ 開啟', 'viewer:1'), button(enabled ? '⛔ 關閉' : '⛔ 關閉（目前）', 'viewer:0')],
    back,
  ]);
}

function accountMenu(user, name) {
  const sub = userTarget(user, name);
  if (!sub) return panel('此帳號已不在你的清單中。', [back]);
  const gen = sub.generation.slice(0, 8);
  return panel(`@${name}\n帳號監看設定`, [
    ...kinds.map(kind => [button(`${labels[kind]}：${sub.notifications[kind].enabled ? '✅ 開啟' : '🔕 關閉'}`, `set:${name}:${kind}:${sub.notifications[kind].enabled ? 0 : 1}:${gen}`)]),
    [button('🗂 一鍵歷史回補', `history:${name}:${gen}`)],
    [button('📦 匯出全部封存', `ex:preview:ig:${name}`)],
    [button('🗑 移除監看', `remove:${name}:${gen}`)],
    [button('⬅️ 帳號清單', 'list:0')], back,
  ]);
}
function listMenu(user, page = 0, overview) { return platformMenu(user, 'ig', page, overview); }

export function authorizeUpdate(settings,update) {
  const message=update?.callback_query?.message||update?.message;
  const from=update?.callback_query?.from||message?.from;
  const id=String(from?.id||'');
  return Number.isSafeInteger(update?.update_id)&&update.update_id>=settings.offset&&!from?.is_bot&&message?.chat?.type==='private'&&String(message.chat.id)===id&&settings.allowedIds.includes(id)&&settings.users[id]?id:null;
}

// Mutate settings and enqueue replies in one durable transaction with the update offset.
// Desired values and subscription generations make repeated/stale buttons harmless.
export function applyUpdate(settings, update, now = Date.now(), statusText = () => '狀態暫時無法取得。', exportEnabled = false, exportAccounts) {
  if (!Number.isSafeInteger(update?.update_id) || update.update_id < settings.offset) return false;
  const callback = update.callback_query;
  const message = callback?.message || update.message;
  const from = callback?.from || message?.from;
  const id = String(from?.id || '');
  settings.offset = update.update_id + 1;
  if (from?.is_bot || message?.chat?.type !== 'private' || String(message.chat.id) !== id || !settings.allowedIds.includes(id)) return true;
  const user = settings.users[id];
  if (!user) return true;
  const inputMessageId = user.waitingMessageId;
  const overviews = {};
  const overview = platform => overviews[platform] ??= statusText.platform?.(id, platform);
  const isArchived = (platform, name) => {
    const sub = user[{ig:'targets', tt:'tiktokTargets', x:'xTargets'}[platform]]?.[name];
    if (!sub) return false;
    const scope = archiveHistoryScope(platform, sub);
    const live = overview(platform)?.archived;
    if (live && Object.hasOwn(live, name)) {
      if (live[name] === true) {
        sub.archivedHistory ||= {};
        sub.archivedHistory[scope] = true;
        return true;
      }
      if (platform === 'ig') {
        if (sub.archivedHistory) delete sub.archivedHistory[scope];
        return false;
      }
    }
    return sub.archivedHistory?.[scope] === true;
  };
  const historyAction = /^(?:(tt|x):)?history:([^:]+):([^:]+)$/.exec(callback?.data || '');
  const historyPlatform = historyAction?.[1] || 'ig';
  const historyName = historyAction?.[2];
  const historySub = historyAction && user[{ig:'targets', tt:'tiktokTargets', x:'xTargets'}[historyPlatform]]?.[historyName];
  const validHistory = historyAction && historySub?.generation?.slice(0, 8) === historyAction[3];
  const archivedText = name => `✅ @${name} 的歷史內容已封存。`;
  const messageId = callback?.message?.message_id || inputMessageId;
  if (messageId && user.historyPanels) delete user.historyPanels[messageId];
  let result;
  const manualJobs = [];
  if (callback) {
    delete user.waiting; delete user.waitingMessageId;
    settings.replies[`ack:${update.update_id}`] = { method: 'answerCallbackQuery', body: { callback_query_id: callback.id }, userId: id, at: now };
    const parts = String(callback.data || '').split(':');
    const [action, name, kind, value, generation] = parts;
    if (id !== settings.ownerId && /^(notifications|media|daily|set|tt:set|x:set|viewer)(:|$)/.test(callback.data)) result = mainMenu();
    else if (validHistory && isArchived(historyPlatform, historyName)) result = panel(archivedText(historyName), [back]);
    else if (action === 'history' && validUsername(name) && userTarget(user, name)?.generation.slice(0, 8) === kind) {
      userTarget(user, name).historyAt = now;
      result = panel(`已申請 @${name} 的貼文、Reels 與精選歷史回補。`, [back]);
    }
    else if (action === 'ex') result = exportCallback(settings, id, callback.data, update.update_id, now, exportEnabled, exportAccounts, messageId);
    else if (action === 'tt') result = tikTokCallback(user, callback.data, now, overview('tt'));
    else if (action === 'x') result = xCallback(settings, user, id, callback.data, update.update_id, now, overview('x'));
    else if (action === 'menu') { delete user.waiting; result = mainMenu(); }
    else if (action === 'ig' && name === 'menu') { delete user.waiting; result = listMenu(user, 0, overview('ig')); }
    else if (action === 'notifications') result = notificationMenu(user);
    else if (action === 'media' && ['0', '1'].includes(name)) {
      const enabled = name === '1';
      if (enabled && user.mediaNotifications === false) user.mediaNotificationsSince = now;
      user.mediaNotifications = enabled;
      result = notificationMenu(user);
    }
    else if (action === 'list' && /^\d{1,5}$/.test(name)) result = listMenu(user, Number(name), overview('ig'));
    else if (action === 'account' && validUsername(name)) result = accountMenu(user, name);
    else if (action === 'add') { user.waiting = 'add'; result = panel('請傳送要監看的 Instagram 使用者名稱，例如 alice 或 @alice。\n按「主選單」可取消。', [back]); }
    else if (action === 'daily' && ['0', '1'].includes(name)) {
      user.daily = name === '1';
      result = notificationMenu(user);
    } else if (action === 'download') {
      delete user.waiting;
      result = panel('直接貼上 Instagram、X 或 TikTok 貼文連結即可下載。\n每則訊息最多 10 個連結；貼上帳號首頁會先詢問是否加入監看。', [back]);
    } else if (action === 'follow' && validUsername(name)) {
      if (!userTarget(user, name)) put(user.targets, name, { ...subscription(now), monitorOnly: true });
      result = accountMenu(user, name);
    } else if (action === 'viewer' && id === settings.ownerId && ['0', '1'].includes(name)) {
      settings.viewer = { enabled: name === '1', updatedAt: now };
      result = viewerMenu(settings);
    } else if (action === 'admin-status' && id === settings.ownerId && /^\d{1,5}$/.test(name)) result = statusText.admin?.(Number(name)) || panel('狀態暫時無法取得。', [back]);
    else if (action === 'status') result = panel(statusText(id), [[button('🔄 重新整理', 'status')], back]);
    else if (action === 'set' && validUsername(name) && kinds.includes(kind) && ['0', '1'].includes(value) && userTarget(user, name)?.generation.slice(0, 8) === generation) {
      const preference = userTarget(user, name).notifications[kind];
      if (preference.enabled !== (value === '1')) { preference.enabled = value === '1'; preference.since = now; }
      result = accountMenu(user, name);
    } else if (['remove', 'delete'].includes(action) && validUsername(name) && userTarget(user, name)?.generation.slice(0, 8) === kind) {
      if (action === 'remove') result = panel(`要從你的清單移除 @${name} 嗎？\n保留本機檔案及歷史紀錄；其他使用者的監看不受影響。`, [[button('確認移除', `delete:${name}:${kind}`)], [button('取消', 'account:' + name)]]);
      else { delete user.targets[name]; result = listMenu(user, 0, overview('ig')); }
    } else result = panel('此選單已過期，請重新選擇。', [back]);
  } else {
    const text = String(message.text || message.caption || '').trim();
    const linkedText = [text, ...(message.entities || message.caption_entities || []).filter(e => e.type === 'text_link' && typeof e.url === 'string').map(e => e.url)].join(' ');
    const totalLinks = (linkedText.match(/(?:https?:\/\/[^\s<>"']+|(?:(?:www|mobile|m|vm|vt)\.)?(?:instagram|x|twitter|fxtwitter|tiktok)\.com\/[^\s<>"']+)/gi) || []).length;
    const ttLinks = totalLinks <= 10 ? (linkedText.match(tikTokLinkPattern) || []) : [];
    let ttResult;
    if (ttLinks.length) {
      let count = 0;
      for (const [i, raw] of ttLinks.entries()) {
        try {
          const url = parseTikTokLink(raw.replace(/[),\]，。！!]+$/, ''));
          const requestId = `${id}-${update.update_id}-${i}`;
          settings.tiktokRequests ||= {};
          settings.tiktokRequests[requestId] = { id: requestId, userId: id, url, at: now };
          manualJobs.push('tt:' + requestId);
          count++;
        } catch {}
      }
      delete user.waiting;
      ttResult = panel(count < ttLinks.length ? '部分 TikTok 連結格式不支援。' : '', []);
    }
    const xResult = totalLinks > 10 || /^\/(start|menu|viewer)(?:@[A-Za-z0-9_]+)?$/i.test(text) ? undefined : xMessage(settings, user, id, text, linkedText, update.update_id, now, manualJobs);
    if (totalLinks > 10) result = panel('每則訊息最多 10 個連結，請分批傳送。', [back]);
    else if (/^\/(start|menu)(?:@[A-Za-z0-9_]+)?$/i.test(text)) { delete user.waiting; result = mainMenu(); }
    else if (id === settings.ownerId && /^\/viewer(?:@[A-Za-z0-9_]+)?$/i.test(text)) { delete user.waiting; result = viewerMenu(settings); }
    else if (/^\/status(?:@[A-Za-z0-9_]+)?$/i.test(text)) result = panel(statusText(id), [[button('🔄 重新整理', 'status')], back]);
    else if (/^\/ttadd(?:@[A-Za-z0-9_]+)?\s+/i.test(text)) result = tikTokMessage(user, text, now);
    else if (ttResult && !xResult && !hasInstagramLinks(linkedText)) result = ttResult;
    else if (xResult && !hasInstagramLinks(linkedText)) result = xResult;
    else if (/https?:\/\/|(?:^|\s)(?:www\.|m\.)?instagram\.com\//i.test(linkedText)) {
      try {
        const links = instagramLinks((xResult ? linkedText.replace(xLinkPattern, '') : linkedText).replace(tikTokLinkPattern, ''));
        if (!links.length) throw Error('MANUAL_INVALID_LINK');
        const profiles = links.filter(link => link.kind === 'profile');
        const content = links.filter(link => !['profile','invalid'].includes(link.kind));
        const invalid = links.filter(link => link.kind === 'invalid');
        settings.manualRequests ||= {};
        for (let i = 0; i < content.length; i++) {
          const jobId = `${id}-${update.update_id}-${i}`;
          manualJobs.push(jobId);
          settings.manualRequests[jobId] = { id: jobId, userId: id, url: content[i].url, at: now };
        }
        delete user.waiting;
        result = panel([...invalid.map(link => `第 ${link.index} 個連結不支援，請確認網址。`),
          ...profiles.map(link => `是否將 @${link.username} 加入你的監看清單？`)].join('\n'),
          [...profiles.map(link => [button(`加入 @${link.username}`, 'follow:' + link.username)]), ...(profiles.length ? [[button('取消', 'menu')]] : [])]);
      } catch (error) {
        result = panel(error.message === 'MANUAL_TOO_MANY_LINKS' ? '每則訊息最多 10 個連結，請分批傳送。' : '目前只接受 Instagram 貼文、Reel、Story、精選或帳號首頁連結，請確認網址。', [back]);
      }
    }
    else if (/^\/igadd(?:@[A-Za-z0-9_]+)?\s+/i.test(text) || user.waiting === 'add') {
      const name = text.replace(/^\/igadd(?:@[A-Za-z0-9_]+)?\s+/i, '').replace(/^@/, '').trim().toLowerCase();
      if (!validUsername(name)) result = panel('使用者名稱格式不正確，請只輸入帳號名稱。', [back]);
      else {
        const existing = !!userTarget(user, name);
        if (!existing) put(user.targets, name, { ...subscription(now), monitorOnly: true });
        delete user.waiting;
        result = panel(`${existing ? '已在你的清單中' : '已加入監看'}：@${name}\n目前可取得的 Story 會依設定通知；舊貼文與精選須另行申請歷史回補。\n若帳號不存在或無法存取，會顯示異常通知。`, [[button('帳號設定', 'account:' + name)], back]);
      }
    }
    else if (user.waiting === 'tt:add') result = tikTokMessage(user, text, now);
    else result = mainMenu();
    if (ttResult && result !== ttResult) result = combinePanels(result, ttResult);
    if (xResult && hasInstagramLinks(linkedText)) result = combinePanels(result, xResult);
  }
  if (id === settings.ownerId && (callback?.data === 'status' || (!callback && /^\/status(?:@[A-Za-z0-9_]+)?$/i.test(String(message.text || '').trim())))) result.reply_markup.inline_keyboard.splice(1, 0, [button('👑 所有監控帳號', 'admin-status:0')]);
  if (exportEnabled && id === settings.ownerId && result?.text?.startsWith('🔔 我的全域通知設定')) result.reply_markup.inline_keyboard.push([button('📦 管理員封存匯出', 'ex:platforms')]);
  if (id !== settings.ownerId && result.reply_markup) {
    result.reply_markup.inline_keyboard = result.reply_markup.inline_keyboard
      .map(row => row.filter(b => !/^(notifications|set:|tt:set:|x:set:)/.test(b.callback_data)))
      .filter(row => row.length);
  }
  let watched = validHistory ? { platform: historyPlatform, name: historyName } : null;
  const rows = result.reply_markup?.inline_keyboard || [];
  for (const row of rows) {
    const match = /^(?:(tt|x):)?history:([^:]+):/.exec(row[0]?.callback_data);
    if (!match) continue;
    const platform = match[1] || 'ig', name = match[2];
    if (isArchived(platform, name)) {
      result.reply_markup.inline_keyboard = rows.filter(item => item !== row);
      result.text += '\n' + archivedText(name);
    } else watched = { platform, name };
    break;
  }
  const historyPanel = watched && !isArchived(watched.platform, watched.name) ? { ...watched, body: result, request: !!validHistory } : null;
  if (historyPanel && Number.isSafeInteger(messageId) && messageId > 0) {
    user.historyPanels ||= {};
    user.historyPanels[messageId] = historyPanel;
  }
  if (user.waiting && Number.isSafeInteger(messageId) && messageId > 0) user.waitingMessageId = messageId;
  else delete user.waitingMessageId;
  if (manualJobs.length) {
    const queueReply = {
      method: 'sendMessage', userId: id, at: now, manualJobs,
      body: { chat_id: id, text: `已加入 ${manualJobs.length} 個連結到下載佇列。完成後會回傳媒體，並保留本機原檔。` },
    };
    if (!result.text.trim()) {
      settings.replies[`reply:${update.update_id}`] = queueReply;
      return true;
    }
    settings.replies[`queue:${update.update_id}`] = queueReply;
  }
  settings.replies[`reply:${update.update_id}`] = {
    method: Number.isSafeInteger(messageId) && messageId > 0 ? 'editMessageText' : 'sendMessage',
    body: { chat_id: id, ...(Number.isSafeInteger(messageId) && messageId > 0 ? { message_id: messageId } : {}), ...result }, userId: id, at: now, ...(historyPanel ? { historyPanel } : {}), ...(user.waiting ? { inputPrompt: user.waiting } : {}),
  };
  return true;
}
