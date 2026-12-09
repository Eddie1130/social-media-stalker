import test from 'node:test';
import assert from 'node:assert/strict';
import { applyUpdate } from '../../src/telegram/telegram-menu.mjs';
import { completedHistoryPanels } from '../../src/telegram/telegram-control.mjs';
import { subscription } from '../../src/telegram/telegram-settings.mjs';
import { tikTokSubscription } from '../../src/tiktok/tiktok-settings.mjs';
import { xSubscription } from '../../src/x/x-settings.mjs';

for (const [platform, key, create, prefix] of [
  ['ig', 'targets', subscription, ''], ['tt', 'tiktokTargets', tikTokSubscription, 'tt:'], ['x', 'xTargets', xSubscription, 'x:'],
]) test(platform + ' replaces the history button and ignores old callbacks after archival', () => {
  const sub = create(1000), user = { [key]: { alice: sub } };
  const settings = { offset: 0, ownerId: '1', allowedIds: ['1'], users: { '1': user }, replies: {} };
  let archived = false;
  const describe = { platform: () => ({ archived: { alice: archived } }) };
  function click(n, data) {
    applyUpdate(settings, { update_id: n, callback_query: { id: String(n), data, from: { id: 1 },
      message: { message_id: 77, chat: { type: 'private', id: 1 } } } }, 2000, describe);
    return settings.replies['reply:' + n].body;
  }
  const action = prefix + 'history:alice:' + sub.generation.slice(0, 8);
  assert.ok(click(1, prefix + 'account:alice').reply_markup.inline_keyboard.flat().some(b => b.callback_data === action));
  click(2, action);
  assert.deepEqual(completedHistoryPanels(settings, describe), []);
  archived = true;
  assert.match(completedHistoryPanels(settings, describe)[0].body.text, /已封存/);
  const account = click(3, prefix + 'account:alice');
  assert.match(account.text, /已封存/);
  assert.ok(!account.reply_markup.inline_keyboard.flat().some(b => b.callback_data === action));
  assert.match(click(4, action).text, /已封存/);
});

test('createCachedJsonReader caches unchanged catalog files and invalidates on update or deletion', async t => {
  const fs = await import('node:fs');
  const os = await import('node:os');
  const path = await import('node:path');
  const { createCachedJsonReader } = await import('../../src/telegram/telegram-control.mjs');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'json-cache-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, 'catalog-1.json');
  fs.writeFileSync(file, JSON.stringify({ version: 1 }));
  const read = createCachedJsonReader();
  const first = read(file, null);
  const second = read(file, null);
  assert.strictEqual(first, second, 'unchanged file should return cached object');
  fs.writeFileSync(file, JSON.stringify({ version: 2, changed: true }));
  const third = read(file, null);
  assert.deepEqual(third, { version: 2, changed: true });
  fs.unlinkSync(file);
  assert.equal(read(file, null), null);
});
