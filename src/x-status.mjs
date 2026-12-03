const count = value => Number.isSafeInteger(value) && value >= 0 ? value : null;
const validTimestamp = value => Number.isFinite(value) && value >= 0 && value <= 8640000000000000;
const username = value => typeof value === 'string' && /^[a-z0-9_]{1,15}$/.test(value) ? value : 'unknown';
const boundedString = (value, max) => typeof value === 'string' && value.length <= max ? value : '';
const ownLabel = (labels, key) => Object.hasOwn(labels, key) ? labels[key] : undefined;
const actionLabels = { resolve: '解析帳號與建立日期', timeline_posts: '抓取近期貼文與回覆時間軸', timeline_media: '抓取近期媒體時間軸',
  export: '匯出貼文資料', importing: '匯入共用封存紀錄', archive: '下載／檢查本機媒體', rendering: '產生 Markdown 與媒體清單',
  finished: '流程已結束', queued: '等待前方歷史回補任務', needs_start: '無法取得帳號建立日期，請稍後重試' };
const hongKongTime = new Intl.DateTimeFormat('zh-TW', { timeZone: 'Asia/Hong_Kong', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' });

function presentableJob(value) {
  const job = value && typeof value === 'object' && !Array.isArray(value) ? value : {};
  return { ...job, status: boundedString(job.status, 32), phase: boundedString(job.phase, 40), reason: boundedString(job.reason, 81),
    username: boundedString(job.username, 15), id: boundedString(job.id, 128) };
}

function currentAction(job) {
  if (job.status === 'needs_start') return actionLabels.needs_start;
  if (job.status === 'queued') return actionLabels.queued;
  if (job.phase === 'waiting' || job.status === 'retry') return /LIMIT|LOCK|WAIT|NO_ACCOUNT|POOL/.test(job.reason || '')
    ? '帳號限流／暫無可用登入，等待重試' : '等待可用帳號或暫時失敗後重試';
  if (job.phase === 'search') {
    const pass = job.progress?.currentPass;
    return pass === 'search_replies' ? '回覆補抓' : pass === 'search_media' ? '媒體補抓' : pass === 'search_verify' ? '交叉驗證補抓' : '搜尋歷史貼文';
  }
  return ownLabel(actionLabels, job.phase) || '工作進度待更新';
}

/** Present only safe, bounded job fields for the Telegram status summary. */
export function simpleXHistory(value, now = Date.now()) {
  const job = presentableJob(value);
  const progress = job.progress || {};
  let detail = currentAction(job), eta = null;
  const done = count(progress.completedWindows), total = count(progress.totalWindows);
  if (job.phase === 'search' && done !== null && total > 0) detail += ` · ${Math.min(99, Math.floor(done / total * 100))}%`;
  const archive = job.archive;
  if (job.phase === 'archive' && archive?.unit === 'post' && count(archive.done) !== null && count(archive.total) !== null) {
    detail += ` · ${Math.min(archive.done, archive.total)}/${archive.total} 篇`;
    // Estimate total completion only after search/import are done and a measurable archive sample exists.
    const start = job.archiveStartedAt, initial = count(job.archiveStartedDone);
    const updated = job.progressUpdatedAt;
    if (validTimestamp(start) && initial !== null && archive.done > initial && archive.done < archive.total && !archive.failed &&
        validTimestamp(updated) && updated <= now && now - updated <= 300000 && updated > start && job.status !== 'retry') {
      // Anchor to the measured progress, so viewing unchanged progress cannot move the prediction.
      eta = updated + (updated - start) / (archive.done - initial) * (archive.total - archive.done);
    }
  }
  if (validTimestamp(job.progressUpdatedAt) && now - job.progressUpdatedAt > 300000) detail += ' · 狀態未更新';
  const estimate = validTimestamp(eta) && eta > now ? `約 ${hongKongTime.format(new Date(eta))}（香港時間）` : '暫時無法估算';
  return `處理中：@${username(job.username)}\n進度：${detail}\n預計完成：${estimate}`;
}
