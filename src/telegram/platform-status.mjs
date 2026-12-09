import { xHistoryReports } from '../x/x-history-status.mjs';
import { simpleXHistory } from '../x/x-status.mjs';
import { isOfficialCount } from '../shared/official-counts.mjs';
import path from 'node:path';
import { platforms } from './platform-menu.mjs';
const amount = value => Number.isSafeInteger(value) && value >= 0 ? value : 0;
const countFormatter = new Intl.NumberFormat('zh-TW');
const phases = { idle: '未開播', offline: '未開播', waiting: '等待檢查', checking: '檢查中', live: '直播中', recording: '錄影中', downloading: '下載中', stopped: '已停止', error: '異常／重試中', failed: '異常／重試中', retry: '等待重試', ready: '正常', complete: '正常', ok: '正常', watching: '監看中', polling: '監看中' };
function archiveCoverageText(metrics) {
  const pairs = metrics.filter(([, archived, official]) => isOfficialCount(archived) && isOfficialCount(official));
  if (!pairs.length) return undefined;
  return `封存／官方參考 ${pairs.map(([label, archived, official]) => `${label} ${countFormatter.format(archived)}/${countFormatter.format(official)}`).join(' · ')}`;
}
export function archiveHistoryScope(platform, sub) {
  if (platform === 'ig') return 'ig:v2';
  if (platform === 'tt') return sub?.notifications?.like?.enabled ? 'likes' : 'default';
  return 'default';
}
export function platformStatus(user, platform, stateDir, read, now = Date.now(), { settings = {}, id } = {}) {
  const config = platforms[platform], names = Object.keys(user?.[config.key] || {}).sort();
  const health = read(path.join(stateDir, platform === 'ig' ? 'health.json' : platform === 'x' ? 'x/health.json' : 'tiktok/catalog/health.json'), null);
  const live = platform === 'tt' ? read(path.join(stateDir, 'tiktok/health.json'), null) : null;
  const fresh = h => h && Number.isFinite(h.at) && Math.abs(now - h.at) <= 120000 && !['stopped', 'fatal'].includes(h.phase);
  const history = platform === 'x' ? xHistoryReports(user, settings, id, stateDir, read, health) : [];
  const archived = Object.create(null);
  const accounts = {}, backfills = {}, accountPending = {}, progress = {}, coverage = Object.create(null); let pending = 0;
  for (const name of names) {
    const before = pending;
    let searching = false, scanKnown = false, scanBlocked = false, processing = false, routineScan = false;
    const sub = user[config.key][name];
    const target = Array.isArray(health?.targets) ? health.targets.find(t => t?.username === name) : (health?.targets && Object.hasOwn(health.targets, name) ? health.targets[name] : undefined);
    let state = !fresh(health) ? '狀態未更新' : !target ? '等待首次檢查' : target.failures ? '異常／重試中' : '正常';
    let icon = state === '正常' ? '🟢' : state.includes('異常') ? '🔴' : '🟡';
    if (health?.enabled === false) { state = '已停用'; icon = '🟡'; }
    if (platform === 'ig' && target?.target && /^\d+$/.test(target.target)) {
      const catalog = read(path.join(stateDir, `catalog-${target.target}.json`), null);
      const assets = Object.values(catalog?.assets || {}), remaining = assets.filter(a => !a?.archiveDone).length;
      pending += remaining;
      const posts = catalog?.posts, reels = catalog?.reels, highlights = catalog?.highlights, avatar = catalog?.avatar;
      coverage[name] = archiveCoverageText([['主網格', target.catalogCoverage?.mainGridPosts, (catalog?.officialCounts || target.catalogCoverage?.officialCounts)?.posts]]);
      const historySynced = (catalog?.historyAt || 0) >= (sub?.historyAt || 0);
      const postsDone = posts?.baseline === true && posts.historyCompleted === true &&
        !posts.backfill && !posts.cursor && !posts.failures && !posts.latestScan?.failures;
      const highlightsDone = highlights?.baseline === true && highlights.historyCompleted === true &&
        !highlights.backfill && !(highlights.todo?.length) && !highlights.failures &&
        !(highlights.todo?.some(item => item?.failures));
      const reelsDone = reels?.baseline === true && reels.historyCompleted === true &&
        !reels.backfill && !reels.cursor && !(reels.todo?.length) && !reels.failures && !reels.latestScan?.failures;
      const avatarDone = !avatar || (avatar.baseline === true && !avatar.failures && !avatar.historyDirty);
      const captionsDone = Object.values(catalog?.captions || {}).every(c => c.savedHash === c.hash);
      archived[name] = Boolean(catalog && historySynced && postsDone && highlightsDone && reelsDone && avatarDone && !remaining && captionsDone);
      scanKnown = typeof posts?.baseline === 'boolean' && typeof highlights?.baseline === 'boolean' && (!reels || typeof reels.baseline === 'boolean');
      searching = scanKnown && (!posts.baseline || !highlights.baseline || (reels ? !reels.baseline : false));
      routineScan = scanKnown && !searching && (!!posts.cursor || !!highlights.todo?.length || !!reels?.cursor || !!reels?.todo?.length);
      scanBlocked = !!(posts?.failures || highlights?.failures || posts?.latestScan?.failures || highlights?.todo?.some(item => item?.failures) || reels?.failures || reels?.latestScan?.failures || reels?.todo?.some(item => item?.failures) || avatar?.failures);
      if (scanKnown && (searching || remaining)) {
        const retrying = (posts.failures > 0 || highlights.failures > 0 || (reels?.failures || 0) > 0 ||
          (Array.isArray(highlights.todo) && highlights.todo.some(item => item?.failures > 0)) ||
          (Array.isArray(reels?.todo) && reels.todo.some(item => item?.failures > 0)));
        const scan = retrying ? '等待重試' : [!posts.baseline ? '貼文搜尋中' : '', reels && !reels.baseline ? 'Reels 搜尋中' : '', !highlights.baseline ? '精選搜尋中' : ''].filter(Boolean).join('、') || '掃描完成';
        // Counts cover discovered assets; search may still discover more, so never claim an overall percentage.
        backfills[name] = `回補：${scan}\n封存：${assets.length ? `${assets.length - remaining}/${assets.length} 個已發現媒體` : '等待搜尋結果'}${fresh(health) ? '' : ' · 狀態未更新'}`;
      }
    } else if (platform === 'x') pending += amount(target?.pending);
    if (platform === 'x') {
      coverage[name] = archiveCoverageText([
        ['貼文', target?.coverage?.uniquePosts, target?.officialCounts?.posts],
        ['自有媒體貼文', target?.coverage?.ownMediaPosts, target?.officialCounts?.mediaPosts],
      ]);
      scanKnown = Number.isFinite(target?.lastSuccess) && target.lastSuccess > 0;
      const incompleteHistory = (Array.isArray(health?.historyJobs) ? health.historyJobs : []).some(item => item?.username === name && item.status !== 'cancelled' && (['partial', 'failed', 'needs_start'].includes(item.status) || amount(item.progress?.partialWindows) > 0 || amount(item.progress?.failedWindows) > 0));
      scanBlocked = incompleteHistory;
      const jobs = history.filter(job => job.username === name), job = jobs[0];
      if (job) {
        scanKnown = true;
        processing = jobs.some(item => ['importing', 'archive', 'rendering'].includes(item.phase) || item.status === 'importing');
        searching = jobs.some(item => item.fetchDone !== true && !['archive', 'rendering', 'finished'].includes(item.phase));
        scanBlocked ||= jobs.some(item => ['retry', 'queued'].includes(item.status));
        backfills[name] = job.status === 'queued' ? '回補：排隊中' : simpleXHistory(fresh(health) ? job : { ...job, progressUpdatedAt: undefined }, now).split('\n').slice(1).join('\n').replace(/^進度：/, '回補：');
        if (!fresh(health) && !backfills[name].includes('狀態未更新')) backfills[name] += ' · 狀態未更新';
        if (jobs.length > 1) backfills[name] += `\n另有 ${jobs.length - 1} 項${jobs.slice(1).every(job => job.status === 'queued') ? '排隊回補' : '回補任務'}`;
      }
    }
    if (platform === 'tt') {
      const states = Object.values(target || {});
      const officialCounts = Object.hasOwn(health?.officialCounts || {}, name) ? health.officialCounts[name] : undefined;
      coverage[name] = archiveCoverageText([
        ['作品', target?.post?.ready, officialCounts?.posts],
        ...(sub.notifications?.like?.enabled && target?.like?.publicLikes === true ? [['讚好', target.like.ready, officialCounts?.likes]] : []),
      ]);
      const kinds = ['post', 'repost', 'story', 'profile'];
      if (sub.notifications?.like?.enabled) kinds.push('like');
      archived[name] = kinds.every(kind => {
        const stream = target?.[kind];
        return stream?.baseline === true && stream.backfill === false &&
          (stream.historyAt > 0 || sub.monitorOnly !== true) && !stream.pending && !stream.unresolved;
      });
      scanKnown = states.some(item => typeof item?.baseline === 'boolean') && states.every(item => typeof item?.baseline === 'boolean' || !item?.pending);
      searching = states.some(item => item?.baseline === false || /分頁|搜尋/.test(item?.phase || ''));
      scanBlocked = states.some(item => item?.unresolved || item?.failures || item?.consecutiveFailures || item?.reason);
      pending += states.reduce((sum, state) => sum + amount(state?.pending), 0);
      const failed = states.some(s => s && (s.reason || s.failures>=3 || /error|fail|異常/.test(s.phase || '')));
      const transient=states.some(s=>(s?.consecutiveFailures||0)>0);
      const ages={story:180000,post:420000,repost:420000,profile:2100000,like:720000};
      const stale=Object.entries(target||{}).some(([kind,s])=>sub.notifications?.[kind]?.enabled&&Number.isFinite(s?.lastSuccess)&&s.lastSuccess>0&&now-s.lastSuccess>(ages[kind]||420000));
      if (fresh(health) && target) { state = failed ? '內容異常／重試中' : '內容正常'; icon = failed ? '🔴' : '🟢'; }
      if(fresh(health)&&target&&!failed&&(transient||stale)){state=transient?'內容暫時失敗／等待重試':'內容更新較慢';icon='🟡';}
      const liveFresh = fresh(live);
      const livePhase = live?.targets && Object.hasOwn(live.targets, name) ? live.targets[name]?.phase : undefined;
      state += ` · LIVE ${liveFresh ? phases[livePhase] || (/^(未開播|錄影中|檢查直播中|監看中|已停止監控|等待重試（\d+\/3）|檢查／錄影異常，重試中)$/.test(livePhase || '') ? livePhase : '等待檢查') : '狀態未更新'}`;
      if (liveFresh && /異常/.test(livePhase || '')) icon = '🔴';
      else if ((!liveFresh || /重試|停止/.test(livePhase || '')) && icon === '🟢') icon = '🟡';
    }
    accountPending[name] = pending - before;
    progress[name] = !fresh(health) || health?.enabled === false || !target || !scanKnown ? '進度待確認' :
      scanBlocked || target.failures ? (searching ? '仍在搜尋新貼文／媒體（等待重試或排程）' : '進度待確認（等待重試或補查）') :
      searching ? '仍在搜尋新貼文／媒體' : processing && accountPending[name] === 0 ? '搜尋完成，媒體處理中' : accountPending[name] > 0 ? '搜尋完成，下載媒體中' : routineScan ? '首次搜尋已完成，例行檢查新內容' : '已完成，持續監控新內容';
    const muted = user.mediaNotifications === false || (sub?.notifications && !Object.values(sub.notifications).some(p => p.enabled));
    accounts[name] = `${icon} @${name} · ${state}${muted ? ' · 🔕' : ''}`;
  }
  const text = [`${config.title}｜${names.length} 個帳號`, ...(names.length ? names.map(name => [accounts[name], progress[name], coverage[name], ...(accountPending[name] > 0 ? [`待下載：${accountPending[name]}`] : [])].filter(Boolean).join('\n')) : ['尚未新增帳號。']), ...(pending > 0 ? [`待下載總數：${pending}`] : [])].join('\n');
  if (platform === 'x') {
    for (const request of Object.values(settings.xRequests || {})) {
      if (request.type !== 'history' || request.start || request.end || !names.includes(request.username) ||
          archived[request.username] || !/^\d{1,20}-\d{1,16}-\d{1,2}$/.test(request.id)) continue;
      const job = read(path.join(stateDir, 'x/jobs', request.id + '.json'), null);
      if (job?.username === request.username && job.status === 'complete' && job.reported === true)
        archived[request.username] = true;
    }
  }
  return { archived, accounts, backfills, accountPending, progress, coverage, pending, text, history };
}
