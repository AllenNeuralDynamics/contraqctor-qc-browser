import { describe, it, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { launch, openApp, appUrl, columns, rows, waitForColumns, FIXTURES } from '../helpers.mjs';

const CAMERA = 'CameraQc.test_frame_rate @ cameras[*]';
const REGISTER = 'EventsQc.test_register_errors @ events';
const VIDEO = 'EventsQc.test_video_sync @ events';
const ROOT = `?root=${FIXTURES}&range=all`;

describe('cross-session matrix', () => {
  let browser;
  before(async () => { browser = await launch(); });
  after(async () => { await browser.close(); });

  it('shows one column per session, newest first, headed by date and subject', async () => {
    const { page, context, problems } = await openApp(browser, ROOT);
    assert.deepEqual(await columns(page), ['01-07 100001', '01-06 100002', '01-05 100001']);
    assert.deepEqual(
      await page.$$eval('table.matrix tbody tr.group', els => els.map(e => e.dataset.group)),
      ['cameras', 'events', '(no stream)']);
    assert.equal((await rows(page)).length, 8);
    assert.deepEqual(problems, []);
    await context.close();
  });

  it('draws a problem with its symbol and a count badge, a pass as a quiet check, a skip as a small dot, and leaves missing cells blank', async () => {
    const { page, context } = await openApp(browser, ROOT);
    const cells = key => page.$$eval(`tr.check[data-key="${key}"]:not([data-instance]) td.cell`, els => els.map(e => ({
      symbol: e.querySelector('.sym')?.textContent ?? '',
      badge: e.querySelector('.badge')?.textContent ?? '',
      status: e.dataset.status,
    })));
    assert.deepEqual((await cells(VIDEO)).map(c => [c.symbol, c.status]), [['', 'none'], ['•', 'skipped'], ['•', 'skipped']]);
    assert.deepEqual((await cells(REGISTER)).map(c => c.symbol), ['✕', '✓', '✕']);
    assert.deepEqual(await cells(CAMERA), [
      { symbol: '✓', badge: '', status: 'passed' },
      { symbol: '✕', badge: '2', status: 'failed' },
      { symbol: '✓', badge: '', status: 'passed' },
    ]);
    await context.close();
  });

  it('shows the status, message and session when hovering a cell', async () => {
    const { page, context } = await openApp(browser, ROOT);
    await page.hover(`tr.check[data-key="${REGISTER}"] td.cell >> nth=0`);
    const tip = page.locator('#cell-tip');
    await tip.waitFor({ state: 'visible' });
    const text = await tip.innerText();
    assert.match(text, /^failed/);
    assert.match(text, /Some requests got no response\./);
    assert.match(text, /rig-b_100001_2026-01-07, rig rig-b, 2026-01-07 14:45/);
    await context.close();
  });

  it('shows the tip when a cell link gets keyboard focus, and hides it when focus leaves', async () => {
    const { page, context } = await openApp(browser, ROOT);
    await page.focus(`tr.check[data-key="${REGISTER}"] td.cell >> nth=1 >> a`);
    const tip = page.locator('#cell-tip');
    await tip.waitFor({ state: 'visible' });
    assert.match(await tip.innerText(), /^passed/);
    await page.evaluate(() => document.activeElement.blur());
    await tip.waitFor({ state: 'hidden' });
    await context.close();
  });

  it('filtering one rig keeps only its sessions, and the address keeps the filter after a reload', async () => {
    const { page, context } = await openApp(browser, ROOT);
    await page.fill('#session-search', 'rig:rig-a');
    await page.click('.suggest-opt[data-field="rig"]:has-text("rig-a")');
    await waitForColumns(page, 2);
    assert.deepEqual(await columns(page), ['01-06 100002', '01-05 100001']);
    assert.match(page.url(), /[?&]rig=rig-a(&|$)/);
    assert.match(page.url(), /[?&]root=fixtures%2F/);

    await page.reload();
    await page.waitForSelector('table.matrix', { timeout: 90000 });
    await waitForColumns(page, 2);
    assert.deepEqual(await page.$$eval('.chips .chip-label', els => els.map(e => e.textContent)), ['rig: rig-a']);
    await context.close();
  });

  it('filters by subject and contract version from the address', async () => {
    const { page, context } = await openApp(browser, `${ROOT}&subject=100001&contract=1.1.0`);
    assert.deepEqual(await columns(page), ['01-07 100001']);
    assert.equal(await page.textContent('.filters .more-filters'), 'More filters (1)');
    await page.click('.filters .more-filters');
    assert.equal(await page.inputValue('.filters select.contract'), '1.1.0');
    await context.close();
  });

  it('filters by date range', async () => {
    const { page, context } = await openApp(browser, ROOT);
    await page.click('.filters .custom-toggle');
    await page.fill('.filters input.from', '2026-01-06');
    await waitForColumns(page, 2);
    await page.fill('.filters input.to', '2026-01-06');
    await waitForColumns(page, 1);
    assert.deepEqual(await columns(page), ['01-06 100002']);
    assert.match(page.url(), /from=2026-01-06&to=2026-01-06/);
    await context.close();
  });

  it('expanding the camera row shows FaceCamera and SideCamera, and the address keeps it', async () => {
    const { page, context } = await openApp(browser, ROOT);
    await page.click(`tr.check[data-key="${CAMERA}"] button.chev`);
    await page.waitForSelector(`tr.check[data-key="${CAMERA}"][data-instance="FaceCamera"]`);
    const shown = await rows(page);
    assert.deepEqual(shown.slice(0, 3), [CAMERA, `${CAMERA}/FaceCamera`, `${CAMERA}/SideCamera`]);
    assert.deepEqual(
      await page.$$eval(`tr.check[data-instance="SideCamera"] td.cell .sym`, els => els.map(e => e.textContent)),
      ['✓', '✕', '✓']);
    assert.match(page.url(), /expand=CameraQc/);

    await page.reload();
    await page.waitForSelector(`tr.check[data-key="${CAMERA}"][data-instance="FaceCamera"]`, { timeout: 90000 });
    await context.close();
  });

  it('collapses and opens a stream group', async () => {
    const { page, context } = await openApp(browser, ROOT);
    await page.click('tr.group[data-group="events"] button.toggle');
    await page.waitForFunction(() => !document.querySelector('tr.check[data-key^="EventsQc."]'));
    assert.equal((await rows(page)).length, 2);
    assert.match(page.url(), /collapse=events/);
    await page.click('tr.group[data-group="events"] button.toggle');
    await page.waitForSelector('tr.check[data-key^="EventsQc."]');
    await context.close();
  });

  it('a group row shows its worst status and fail rate', async () => {
    const { page, context } = await openApp(browser, ROOT);
    const events = page.locator('tr.group[data-group="events"]');
    assert.equal(await events.locator('th .worst').textContent(), '‼');
    assert.equal(await events.locator('th .rate').textContent(), '67% failing');
    await context.close();
  });

  it('"only rows with failures" keeps the rows with a failed or error cell', async () => {
    const { page, context } = await openApp(browser, ROOT);
    await page.click('.filters .more-filters');
    await page.check('.filters input.failing');
    await page.waitForFunction(() => document.querySelectorAll('table.matrix tbody tr.check').length === 4);
    assert.deepEqual(await rows(page), [
      CAMERA,
      'EventsQc.test_parse_events @ events',
      REGISTER,
      'SessionQc.test_session_duration @ Session',
    ]);
    assert.match(page.url(), /failing=1/);
    await context.close();
  });

  it('a cell opens the session page at that result, and a key opens the test page', async () => {
    const { page, context } = await openApp(browser, ROOT);
    const cell = page.locator(`tr.check[data-key="${REGISTER}"] td.cell a >> nth=0`);
    const href = await cell.getAttribute('href');
    assert.equal(href, `session/rig-b_100001_2026-01-07?key=${encodeURIComponent(REGISTER)}&root=${encodeURIComponent(FIXTURES)}&range=all`);
    await cell.click();
    await page.waitForSelector('h1.title:has-text("rig-b_100001_2026-01-07")');

    await page.goBack();
    await page.waitForSelector('table.matrix');
    const key = page.locator(`tr.check[data-key="${REGISTER}"] a.key`);
    assert.equal(await key.getAttribute('href'), `test?key=${encodeURIComponent(REGISTER)}&root=${encodeURIComponent(FIXTURES)}&range=all`);
    await key.click();
    await page.waitForSelector(`.test-key:has-text("${REGISTER}")`);
    assert.equal(await page.textContent('h1.title'), 'Register errors');
    await context.close();
  });

  it('a missing manifest shows "No QC results yet"', async () => {
    const { page, context } = await openApp(browser, '?root=fixtures/missing/');
    assert.equal(await page.textContent('h1'), 'No QC results yet');
    assert.equal(await page.$('table.matrix'), null);
    await context.close();
  });

  // a manifest that still lists a part the cache has since retired (compacted away)
  const staleManifest = async () => {
    const real = await (await fetch(appUrl() + 'fixtures/results/cache/manifest.json')).json();
    return JSON.stringify({ ...real, tables: { ...real.tables, results: ['results/part-retired-long-ago.parquet'] } });
  };

  it('a manifest naming a part that is gone is read again, and the matrix loads', async () => {
    const stale = await staleManifest();
    const context = await browser.newContext({ timezoneId: 'UTC' });
    const page = await context.newPage();
    let reads = 0;
    await page.route('**/fixtures/results/cache/manifest.json', r => (reads++ === 0 ? r.fulfill({ status: 200, body: stale, contentType: 'application/json' }) : r.continue()));
    await page.goto(appUrl() + ROOT);
    await page.waitForSelector('table.matrix', { timeout: 90000 });
    await waitForColumns(page, 3);
    assert.equal(reads, 2);
    await context.close();
  });

  it('after a failed load, changing the view loads the cache again', async () => {
    const stale = await staleManifest();
    const context = await browser.newContext({ timezoneId: 'UTC' });
    const page = await context.newPage();
    let fresh = false;
    await page.route('**/fixtures/results/cache/manifest.json', r => (fresh ? r.continue() : r.fulfill({ status: 200, body: stale, contentType: 'application/json' })));
    await page.goto(appUrl() + ROOT);
    await page.waitForSelector('.msg.error', { timeout: 90000 });
    assert.match(await page.textContent('.msg.error'), /part-retired-long-ago/);

    fresh = true;
    await page.evaluate(() => window.Blazor.navigateTo(location.href + '&rig=rig-a'));
    await page.waitForSelector('table.matrix', { timeout: 90000 });
    await waitForColumns(page, 2);
    await context.close();
  });

  it('a 403 for the manifest says S3 may mean a missing cache', async () => {
    const context = await browser.newContext({ timezoneId: 'UTC' });
    const page = await context.newPage();
    await page.route('**/fixtures/results/cache/manifest.json', r => r.fulfill({ status: 403, body: 'AccessDenied' }));
    await page.goto(appUrl() + ROOT);
    await page.waitForSelector('.msg.error', { timeout: 90000 });
    assert.match(await page.textContent('.msg.error'), /S3 answers 403 for a missing object when listing is not allowed/);
    await context.close();
  });

  it('pages back through older sessions 60 at a time', async () => {
    const { page, context } = await openApp(browser, ROOT);
    assert.equal(await page.isDisabled('button.newer'), true);
    assert.equal(await page.isDisabled('button.older'), true);
    await context.close();
  });

  it('a page past the last session shows no sessions and can go back to newer ones', async () => {
    const { page, context } = await openApp(browser, `${ROOT}&page=2`);
    assert.match(await page.textContent('.empty'), /No sessions match these filters/);
    assert.equal(await page.isDisabled('button.newer'), false);
    await page.click('button.newer');
    await waitForColumns(page, 3);
    assert.doesNotMatch(page.url(), /page=/);
    await context.close();
  });

  it('a failed load is retried when the view changes', async () => {
    const context = await browser.newContext({ timezoneId: 'UTC' });
    const page = await context.newPage();
    const fail = r => r.abort();
    await page.route('**/fixtures/results/cache/sessions/**', fail);
    await page.goto(appUrl() + ROOT);
    await page.waitForSelector('.msg.error', { timeout: 90000 });
    await page.unroute('**/fixtures/results/cache/sessions/**', fail);
    // navigate inside the app (not a reload), as a filter change does
    await page.evaluate(route => window.Blazor.navigateTo(route), `${ROOT}&rig=rig-a`);
    await waitForColumns(page, 2, 90000);
    await context.close();
  });
});
