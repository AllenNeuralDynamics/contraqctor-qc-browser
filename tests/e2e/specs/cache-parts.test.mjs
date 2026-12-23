import { describe, it, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { launch, appUrl, FIXTURES, waitForColumns } from '../helpers.mjs';

const ROOT = `root=${encodeURIComponent(FIXTURES)}&range=all`;
const PART = /\/fixtures\/results\/cache\/(sessions|results|metrics)\/[^/]+\.parquet/;

/** A fresh context that records the requests for cache parts, as [resource type, method]. */
async function recording(browser) {
  const context = await browser.newContext({ timezoneId: 'UTC' });
  const requests = [];
  context.on('request', r => { if (PART.test(r.url())) requests.push([r.resourceType(), r.method()]); });
  return { context, page: await context.newPage(), requests };
}

describe('cache parts: downloaded whole once, kept in the browser', () => {
  let browser;
  before(async () => { browser = await launch(); });
  after(async () => { await browser.close(); });

  it('downloads each part once with fetch, and reads it from the browser on the next load', async () => {
    const { context, page, requests } = await recording(browser);
    await page.goto(appUrl() + `?${ROOT}`);
    await waitForColumns(page, 3, 90000);
    // three tables of one part each, each fetched whole (a GET), none read by DuckDB over HTTP
    assert.deepEqual(requests, [['fetch', 'GET'], ['fetch', 'GET'], ['fetch', 'GET']]);
    const stored = await page.evaluate(async () => (await (await caches.open('qc-cache-parts-v1')).keys()).length);
    assert.equal(stored, 3);

    requests.length = 0;
    await page.reload();
    await waitForColumns(page, 3, 90000);
    assert.deepEqual(requests, []);
    await context.close();
  });

  it('reads the parts over HTTP when they cannot be fetched', async () => {
    const { context, page, requests } = await recording(browser);
    // fetch is refused (as without CORS); DuckDB's own requests still go through
    await page.route(PART, route => route.request().resourceType() === 'fetch' ? route.abort() : route.continue());
    await page.goto(appUrl() + `?${ROOT}`);
    await waitForColumns(page, 3, 90000);
    assert.ok(requests.some(([type]) => type !== 'fetch'), JSON.stringify(requests));
    await context.close();
  });
});
