import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { test } from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';
import { chromium } from 'playwright-core';

const enabled = process.env.VIEWER_E2E === '1';

async function startFixture(t) {
  const root = await mkdtemp(join(tmpdir(), 'viewer-e2e-'));
  const launch = 'import sys; sys.path.insert(0, "test/python"); from viewer_fixture import serve_fixture; serve_fixture(sys.argv[1])';
  const server = spawn(process.env.VIEWER_PYTHON || 'python3', ['-c', launch, root], {
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let stderr = '';
  server.stderr.setEncoding('utf8').on('data', (chunk) => { stderr += chunk; });
  t.after(async () => {
    if (server.exitCode === null && server.signalCode === null && server.pid) {
      const exited = once(server, 'exit');
      server.kill();
      await exited;
    }
    await rm(root, { recursive: true, force: true });
  });
  const port = await new Promise((resolve, reject) => {
    const timeout = setTimeout(() => reject(new Error(`Viewer fixture startup timed out\n${stderr}`)), 7000);
    timeout.unref();
    const lines = createInterface({ input: server.stdout });
    server.once('error', reject);
    server.once('close', (code) => {
      clearTimeout(timeout);
      reject(new Error(`Viewer fixture exited with ${code}\n${stderr}`));
    });
    lines.on('line', (line) => {
      const match = /^Archive Viewer listening on 127\.0\.0\.1:(\d+)$/.exec(line);
      if (match) {
        clearTimeout(timeout);
        resolve(match[1]);
      }
    });
  });
  const base = `http://127.0.0.1:${port}`;
  for (let attempt = 0; attempt < 40; attempt += 1) {
    if ((await fetch(`${base}/health`)).ok) return base;
    await delay(100);
  }
  throw new Error(`Viewer index did not become ready\n${stderr}`);
}

async function assertNoOverflow(page) {
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth),
    `Horizontal overflow at ${page.url()}`);
}

test('Viewer v2 in desktop and mobile viewports', { skip: !enabled, timeout: 90000 }, async (t) => {
  const base = await startFixture(t);
  const browser = await chromium.launch({ executablePath: process.env.VIEWER_CHROMIUM_PATH || undefined });
  t.after(() => browser.close());
  for (const [name, viewport, mobile] of [
    ['desktop', { width: 1440, height: 900 }, false], ['mobile', { width: 390, height: 844 }, true],
  ]) {
    await t.test(name, async (sub) => {
      const context = await browser.newContext({ viewport, isMobile: mobile, hasTouch: mobile, acceptDownloads: true });
      sub.after(() => context.close());
      const page = await context.newPage();
      page.setDefaultTimeout(6500);
      const unexpected = [];
      page.on('pageerror', (error) => unexpected.push(error.message));
      page.on('console', (message) => {
        if (message.type() === 'error' && !message.location().url.includes('/api/avatar/')) unexpected.push(message.text());
      });
      await page.route('**/*', (request) => {
        if (new URL(request.request().url()).origin === base) return request.continue();
        unexpected.push(`External request: ${request.request().url()}`);
        return request.abort();
      });

      await page.goto(base);
      await page.getByRole('heading', { name: '封存總覽' }).waitFor();
      assert.equal(await page.locator('.home-entry').count(), 4);
      await assertNoOverflow(page);

      for (const [platform, tab, tabValue] of [['ig', 'Reels', 'reels'], ['x', '媒體', 'media'], ['tt', 'LIVE 錄影', 'live']]) {
        await page.goto(base);
        await page.locator(`.home-entry[href="/${platform}"]`).click();
        await page.getByRole('link', { name: '瀏覽封存內容' }).click();
        await page.waitForURL(`**/${platform}/alice`);
        await page.getByRole('button', { name: tab, exact: true }).click();
        await page.waitForURL((url) => url.searchParams.get('tab') === tabValue);
        const search = page.getByRole('searchbox', { name: '搜尋封存內容' });
        await search.fill('archive');
        await page.waitForURL((url) => url.searchParams.get('q') === 'archive');
        const sortSelect = page.locator('[data-viewer-sort]');
        await sortSelect.selectOption('size_desc');
        await page.waitForURL((url) => url.searchParams.get('sort') === 'size_desc');
        await page.locator('[data-viewer-sort-direction]').click();
        await page.waitForURL((url) => url.searchParams.get('sort') === 'size_asc');
        assert.equal(await sortSelect.inputValue(), 'size_asc');
        await page.locator('[data-viewer-filter]').click();
        const dialog = page.getByRole('dialog', { name: '篩選封存內容' });
        await dialog.waitFor();
        assert.equal(await dialog.locator('select[name="sort"]').inputValue(), 'size_asc');
        await dialog.getByRole('button', { name: '套用' }).click();
        await dialog.waitFor({ state: 'hidden' });
        await assertNoOverflow(page);
      }

      await page.goto(`${base}/status`);
      await page.getByText('ig-watch', { exact: true }).first().waitFor();
      const account = page.locator('details').filter({ hasText: '@alice' }).first();
      await account.locator('summary').click();
      assert.equal(await account.evaluate((detail) => detail.open), true);
      await assertNoOverflow(page);

      await page.goto(`${base}/x/alice/relationships`);
      await page.getByRole('button', { name: /^互追/ }).click();
      await page.getByRole('searchbox', { name: '搜尋成員' }).fill('bravo');
      await page.waitForURL((url) => url.searchParams.get('q') === 'bravo');
      if (mobile) await page.getByText('排序與檢視', { exact: true }).click();
      await page.getByLabel('排序', { exact: true }).selectOption('followers:desc');
      await page.getByText('@bravo', { exact: true }).waitFor();
      await page.getByRole('button', { name: '標為已檢視', exact: true }).click();
      await page.reload();
      await page.getByRole('button', { name: '已檢視', exact: true }).waitFor();
      const download = page.waitForEvent('download');
      await page.getByRole('link', { name: /匯出追蹤者 CSV/ }).click();
      const csv = await readFile(await (await download).path());
      assert.ok(csv.subarray(0, 3).equals(Buffer.from([0xef, 0xbb, 0xbf])));
      assert.match(csv.toString('utf8'), /bravo/);
      await assertNoOverflow(page);
      assert.deepEqual(unexpected, []);
    });
  }
});
