import assert from 'node:assert/strict';
import { test } from 'node:test';
import { isLiveRecording, splitMedia, tiktokTabs } from '../../viewer/web/pages/tiktok.js';

test('TikTok tabs map to all five archived streams', () => {
  assert.deepEqual(Object.fromEntries(tiktokTabs.map(tab => [tab.value, tab.kinds])), {
    videos: ['post'], reposts: ['repost'], likes: ['like'], stories: ['story'], live: ['live'],
  });
});

test('TikTok treats LIVE kind and explicit LIVE metadata as recordings', () => {
  assert.equal(isLiveRecording({ kind: 'live' }), true);
  assert.equal(isLiveRecording({ kind: 'post', meta: { isLive: true } }), true);
  assert.equal(isLiveRecording({ kind: 'post' }), false);
});

test('TikTok Photo Mode retains its visual sequence and separates audio attachments', () => {
  const one = { type: 'image', index: 1 };
  const audio = { type: 'audio', index: 2 };
  const two = { type: 'image', index: 3 };
  assert.deepEqual(splitMedia([one, audio, two]), { visual: [one, two], audio: [audio], photoMode: true });
  assert.equal(splitMedia([one, { type: 'video' }]).photoMode, false);
  assert.equal(splitMedia([audio]).photoMode, false);
});
