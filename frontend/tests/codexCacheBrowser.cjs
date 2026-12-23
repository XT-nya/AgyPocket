// Real IndexedDB, separate disposable browser context, synthetic chat content.
// Run by codexMobile.cjs, after the mobile gateway and file checks.
const assert = require('node:assert/strict');

module.exports = async function checkRetention(browser, origin) {
  const ctx = await browser.newContext({ serviceWorkers: 'block' });
  try {
    const page = await ctx.newPage();
    await page.route(origin + '/cache-fixture', route =>
      route.fulfill({ status: 200, contentType: 'text/html', body: '<!doctype html><title>Cache</title>' }));
    await page.goto(origin + '/cache-fixture');
    const results = await page.evaluate(async () => {
      const { CodexCache, clearCodexCache } = await import('/src/storage/codexCache.ts');
      const day = 86400000;
      let now = 10000 * day;
      Date.now = () => now;
      const scope = 'a'.repeat(32);
      const ids = Array.from({ length: 53 }, (_, i) => 't' + (100 + i));
      const keep = { count: 65, days: 45 };
      const first = new CodexCache(scope);
      const stop = first.start();
      first.authorize(ids);
      if (!await first.configure(keep)) throw Error('policy not stored');
      const big = 3 * 1024 * 1024;
      for (const id of ids) {
        now++;
        if (!await first.saveRecent({
          thread: { id, status: 'idle' },
          items: [{ id, role: 'assistant', text: 'x'.repeat(id === ids[0] ? big : 384 * 1024) }],
        })) throw Error('write failed ' + id);
      }
      const stored = first.savedIds().size;
      stop();
      now += 14 * day;
      // Apply preferences while still in the Antigravity tab, before any
      // visible threads have been fetched. Re-opening must preserve history.
      const cache = new CodexCache(scope);
      const close = cache.start();
      await cache.configure(keep);
      const locked = !await cache.restore(ids[0]);
      cache.authorize(ids);
      await cache.configure(keep);
      const cold = cache.savedIds().size;
      const large = (await cache.restore(ids[0]))?.value.items[0].text.length;
      await cache.configure({ count: null, days: null });
      now += 365 * day;
      const forever = (await cache.restore(ids[1]))?.value.thread.id;
      await cache.configure({ count: 3, days: null });
      const retained = [...cache.savedIds()].sort();
      const oldestGone = !await cache.restore(ids[0]);
      await cache.configure({ count: 100, days: 30 });
      const expired = cache.savedIds().size;
      await clearCodexCache();
      close();
      return { stored, locked, cold, large, forever, retained, oldestGone, expired };
    });
    assert.deepEqual(results, { stored: 53, locked: true, cold: 53, large: 3 * 1024 * 1024, forever: 't101',
      retained: ['t150', 't151', 't152'], oldestGone: true, expired: 0 });
    console.log('PASS browser IndexedDB: 53 histories >20 MiB, 3 MiB item, 14 days, forever, shrink, expiry');
  } finally { await ctx.close(); }
};
