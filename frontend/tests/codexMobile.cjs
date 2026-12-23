// Invoked by backend/tests/smoke_codex_mobile.py in a disposable directory.
const { chromium } = require('playwright-core');
const { randomUUID } = require('node:crypto');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

async function run() {
  const [target, rawWidth, output] = process.argv.slice(2);
  const width = Number(rawWidth);
  assert.ok(/^\d+$/.test(target) && Number(target) > 0 && Number(target) < 65536);
  assert.ok(path.basename(path.dirname(process.cwd())).startsWith('agy-smoke-'));
  const root = path.resolve(__dirname, '..');
  const http = 'http://127.0.0.1:' + target;
  const errors = [], posts = [], transfers = [];
  // Chromium's download manager can bypass page request events. Check
  // the actual proxy so that a duplicate or eager wire transfer fails.
  const apiProxy = { target: http, configure(proxy) {
    proxy.on('proxyReq', (outgoing, incoming) => {
      const url = new URL(incoming.url, http);
      if (/\/(files|downloads)\//.test(url.pathname)) {
        transfers.push(incoming.method);
        if (url.search || /[.](csv|md)|%[0-9A-F]{2}/i.test(url.pathname)) errors.push('private download URL');
      }
    });
  } };
  const { createServer } = await import('vite');
  const vite = await createServer({
    root, cacheDir: path.resolve('deps'), logLevel: 'silent',
    server: { host: '127.0.0.1', port: 0, hmr: false,
      proxy: { '/api': apiProxy, '/pair': http, '/ws': { target: 'ws://127.0.0.1:' + target, ws: true } } },
  });
  let browser;
  try {
    await vite.listen();
    assert.equal(vite.config.server.proxy['/api'].target, http);
    assert.equal(vite.config.server.proxy['/ws'].target, 'ws://127.0.0.1:' + target);
    browser = await chromium.launch({ executablePath: process.env.AGYPOCKET_TEST_CHROME, headless: true,
      args: ['--disable-background-networking', '--no-proxy-server',
        '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'] });
    const ctx = await browser.newContext({
      viewport: { width, height: width === 320 ? 650 : 844 }, deviceScaleFactor: 1, hasTouch: true,
      isMobile: true, serviceWorkers: 'block', locale: 'zh-CN', reducedMotion: 'reduce',
    });
    await ctx.addInitScript(w => {
      if (location.protocol === 'http:') localStorage.setItem('agypocket-color-scheme', w === 320 ? 'light' : 'dark');
    }, width);
    const page = await ctx.newPage();
    page.setDefaultTimeout(16000);
    page.on('pageerror', e => errors.push(e.message.slice(0, 96)));
    page.on('request', r => {
      const url = new URL(r.url());
      if (url.pathname.endsWith('/send') && r.method() === 'POST') {
        const body = r.postDataJSON();
        posts.push([body.mode, (body.images || []).length]);
      }
      if (url.pathname.startsWith('/api/desktop/') || url.pathname.endsWith('/open')) errors.push('desktop access');
      if (url.pathname.includes('/images/') && url.searchParams.has('token')) errors.push('token in URL');
    });
    page.on('response', r => {
      if (r.url().includes('/api/codex/') && !r.ok()) errors.push('HTTP ' + r.status());
    });
    async function check(label) {
      const overflow = await page.evaluate(() => [document.documentElement, ...document.querySelectorAll(
        '.cx-controls,.cx-bottom,.cx-cached,.cx-composer,.cx-cache-tools,.cx-history,.cxt-file,.cx-rule,.cx-cache-body,nav'
      )].filter(el => el.scrollWidth - el.clientWidth > 1).map(el => el.className));
      assert.deepEqual(overflow, []);
      if (output) await page.screenshot({ path: path.join(output, label + '.png'), animations: 'disabled' });
    }
    const checkCache = async expected => page.waitForFunction(async want => {
      const open = indexedDB.open('agypocket-codex-v1', 1);
      const db = await new Promise(y => { open.onsuccess = () => y(open.result); });
      if (!db.objectStoreNames.contains('meta')) return false;
      const tx = db.transaction(['data', 'meta']);
      const all = name => new Promise(y => {
        const q = tx.objectStore(name).getAll();
        q.onsuccess = () => y(q.result);
      });
      const [meta, rows] = await Promise.all([all('meta'), all('data')]);
      db.close();
      if (!want) return !meta.length && !rows.length;
      const json = JSON.stringify(rows);
      if (/data:image|steer_turn_id|writer_held|device_token|questions|relay|ticket|\/downloads\//.test(json)) throw Error('Unsafe cache');
      return meta.some(r => r.kind === 'thumb') && meta.some(r => r.kind === 'history');
    }, expected);

    await page.goto('http://127.0.0.1:' + vite.httpServer.address().port);
    const pass = randomUUID();
    await page.locator('#agy-passphrase').fill(pass);
    await page.locator('#agy-passphrase-confirm').fill(pass);
    await page.locator('button[type=submit]').click();
    await page.locator('nav button').filter({ hasText: 'Codex' }).click();
    const input = page.locator('.cx-composer textarea');
    const button = page.locator('.cx-send');
    const file = path.resolve(root, '../docs/screenshots/desktop-board.png');
    const picker = page.getByLabel('选择要发送的图片');
    await picker.setInputFiles(file);
    await input.fill('请帮我看看这张图的布局');
    await button.click();
    await page.locator('.cx-stop').waitFor();
    await picker.setInputFiles(file);
    await page.locator('.cx-drafts img').waitFor();
    await check('append');
    await page.locator('.cx-send[aria-label="追加到当前回合"]').click();
    await page.locator('.cx-drafts').waitFor({ state: 'hidden' });
    fs.writeFileSync('finish', '1');
    await page.locator('.cx-state').filter({ hasText: '可续聊' }).waitFor();
    const own = page.locator('.cxt-user .cxt-image img');
    const reply = page.locator('.cxt-reply .cxt-image img');
    // A short phone can have the first picture above the scrolling viewport.
    // Visit both messages so lazy previews are expected to be loaded.
    const seePictures = async () => {
      for (const n of [0, 1]) {
        const picture = page.locator('.cxt-user .cxt-image').nth(n);
        await picture.scrollIntoViewIfNeeded();
        await picture.locator('img').waitFor();
      }
      await page.locator('.cxt-reply .cxt-image').last().scrollIntoViewIfNeeded();
      await reply.last().waitFor();
    };
    await seePictures();
    for (const pic of [own.nth(1), reply.last()]) {
      await pic.click();
      await page.locator('a[download]').filter({ hasText: '原图' }).waitFor();
      await page.getByLabel('放大', { exact: true }).click();
      await page.getByLabel('关闭大图预览').click();
    }
    assert.deepEqual(posts, [['send', 1], ['steer', 1]]);
    assert.equal(await page.locator('.cx-queue').count(), 0);
    await checkCache(true);
    await page.getByText('已追加到当前回合', { exact: true }).waitFor({ state: 'hidden' });
    await check('pictures');
    console.log('PASS two native inputs, assistant Markdown, full-size pictures, authenticated thumbnails');

    const card = page.getByRole('button', { name: '下载 工作台说明 (1).md' });
    await card.waitFor();
    assert.equal(await page.locator('.cxt-file').count(), 2);
    assert.deepEqual(transfers, []);
    await page.locator('.cxt-file').last().scrollIntoViewIfNeeded();
    await check('files');
    const openPrefs = async () => {
      await page.getByLabel('打开设置').click();
      const prefs = page.locator('dialog[open] .cx-cache-settings');
      await prefs.locator('summary').click();
      await prefs.getByLabel('会话数量').waitFor();
      return prefs;
    };
    const prefs = await openPrefs();
    assert.equal(await prefs.getByLabel('会话数量').inputValue(), '40');
    assert.equal(await prefs.getByLabel('保留时间').inputValue(), '7');
    await prefs.getByText('已缓存 1 个会话').waitFor();
    await prefs.getByLabel('会话数量').fill('-1');
    assert.equal(await prefs.getByText('保存缓存设置').isDisabled(), true);
    await prefs.getByLabel('会话数量').fill('0.5');
    assert.equal(await prefs.getByText('保存缓存设置').isDisabled(), true);
    await prefs.getByLabel('会话数量').fill('83');
    await prefs.getByText('永久保留', { exact: true }).click();
    await prefs.getByText('保存缓存设置').click();
    await prefs.getByText('已保存到本机').waitFor();
    await check('retention');
    await page.getByLabel('关闭设置').click();

    fs.writeFileSync('delay', '1');
    await page.reload();
    await page.locator('.cx-cached').waitFor();
    await card.waitFor();
    assert.ok(await card.isDisabled());
    assert.deepEqual(transfers, []);
    await seePictures();
    assert.equal(await own.count(), 2);
    await input.fill('只读核对');
    assert.ok(await button.isDisabled());
    await check('cached');
    fs.unlinkSync('delay');
    await page.locator('.cx-cached').waitFor({ state: 'hidden' });
    await page.waitForFunction(() => !document.querySelector('.cx-send').disabled);
    await input.fill('');
    await page.waitForFunction(() => !document.querySelector('.cxt-file button')?.disabled);
    assert.deepEqual(transfers, []);
    const download = page.waitForEvent('download');
    await card.click();
    const received = await download;
    assert.equal(received.suggestedFilename(), '工作台说明 (1).md');
    assert.equal(fs.readFileSync(await received.path(), 'utf8'), '# 工作台\n手机按需下载测试');
    assert.deepEqual(transfers, ['POST', 'GET']);
    await checkCache(true);
    console.log('PASS no eager file reads over HTTP, cache reload, single requested download and exact UTF-8 bytes');
    // Simulate the existing Android WebView callback. The initial request
    // should only hand the URL and filename to the native cookie-aware reader.
    await page.evaluate(() => { window.AgyPocketNative = { isNativeApp: () => true }; });
    const handoff = page.waitForEvent('download');
    await page.getByRole('button', { name: '下载 任务清单.csv' }).click();
    const metadata = await handoff;
    assert.equal(metadata.suggestedFilename(), '任务清单.csv');
    assert.equal(fs.statSync(await metadata.path()).size, 0);
    const actual = await ctx.request.get(metadata.url(), { maxRedirects: 0 });
    assert.equal(actual.status(), 200);
    assert.equal(await actual.text(), '任务,进度\n工作台,完成');
    assert.deepEqual(transfers, ['POST', 'GET', 'POST', 'GET', 'GET']);
    await page.evaluate(() => { delete window.AgyPocketNative; });
    console.log('PASS simulated Android download handoff: attachment headers then one cookie-bound payload');
    await page.getByLabel('连接与会话详情').click();
    await page.getByText('最多 83 个 · 永久保留').waitFor();
    await page.getByText('清除本机 Codex 缓存').click();
    await checkCache(false);
    assert.equal(posts.length, 2);
    console.log('PASS cached conversation reload, no automatic replay, read-only guard, cache clear');

    await page.keyboard.press('Escape');
    await page.getByLabel('新建会话', { exact: true }).filter({ visible: true }).first().click();
    await input.fill('核对消息同步');
    await button.click();
    await page.locator('.cxt-user').filter({ hasText: '核对消息同步' }).waitFor();
    await page.locator('.cx-state').filter({ hasText: '可续聊' }).waitFor();
    await page.getByLabel('会话列表', { exact: true }).click();
    const drawer = page.locator('dialog.cx-drawer');
    await drawer.locator('.cx-thread').nth(1).waitFor();
    await drawer.locator('button').filter({ hasText: '缓存最近' }).click();
    await drawer.locator('.cx-saved').nth(1).waitFor();
    await drawer.locator('button[aria-pressed=false]').filter({ hasText: '已缓存' }).click();
    await check('library');
    await drawer.locator('.cx-thread').filter({ hasText: '看看这张图' }).click();
    await seePictures();
    assert.equal(await page.locator('.cxt-user').filter({ hasText: '核对消息同步' }).count(), 0);
    await openPrefs();
    await prefs.getByLabel('会话数量').fill('1');
    await prefs.getByLabel('保留时间').fill('13');
    await prefs.getByText('保存后会移除 1 个会话的本机缓存', { exact: false }).waitFor();
    await prefs.getByText('保存缓存设置').click();
    await prefs.getByText('最多 1 个 · 保留 13 天').waitFor();
    await prefs.getByText('已保存到本机').waitFor();
    await page.waitForFunction(async () => {
      const req = indexedDB.open('agypocket-codex-v1', 1);
      const db = await new Promise(y => { req.onsuccess = () => y(req.result); });
      const query = db.transaction('meta').objectStore('meta').getAll();
      const rows = await new Promise(y => { query.onsuccess = () => y(query.result); });
      db.close();
      const left = rows.filter(r => r.kind === 'history');
      return left.length === 1 && rows.filter(r => r.kind === 'thumb').every(r =>
        r.key.split('/')[2] === left[0].key.split('/')[2]);
    });
    await prefs.getByText('不限数量', { exact: true }).click();
    await prefs.getByText('永久保留', { exact: true }).click();
    await prefs.getByText('保存缓存设置').click();
    await prefs.getByText('不限数量 · 永久保留').waitFor();
    await page.getByLabel('关闭设置').click();
    assert.deepEqual(transfers, ['POST', 'GET', 'POST', 'GET', 'GET']);
    assert.deepEqual(errors, []);
    console.log('PASS custom counts, durations, permanent mode, immediate eviction and unlimited history');
    console.log('PASS batch caching, filtering, thread isolation and mobile layout at', width);
    await ctx.close();
    if (width === 390) {
      await require('./codexCacheBrowser.cjs')(browser, 'http://127.0.0.1:' + vite.httpServer.address().port);
    }
  } finally {
    await browser?.close();
    await vite.close();
  }
}
run().catch(e => { console.error(e.message.slice(0, 180), e.message.slice(-570)); process.exitCode = 1; });
