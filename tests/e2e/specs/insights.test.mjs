import { describe, it, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync } from 'node:fs';
import path from 'node:path';
import { launch, openApp, waitForColumns, columns } from '../helpers.mjs';

// the insights fixture: 210 sessions from 2026-09-07 to 2026-11-15 on 34 rigs, contract 1.0.0 then 2.0.0
const ROOT = 'root=fixtures/insights/&range=all';
const ROOT_D = `root=${encodeURIComponent('fixtures/insights/')}`;
// written addresses name all time (not the default); dates instead of a preset need no range
const ROOT_Q = `${ROOT_D}&range=all`;
const READY = '.insight svg, .insight table.heat, .insight .empty:not(.loading), .insight .msg.error, .msg.error';
const TEST_READY = '.test-page .charts, .test-page .empty:not(.loading), .test-page .msg.error';
const PARSE = 'EventsQc.test_parse_events @ events';
const REGISTER = 'EventsQc.test_register_errors @ events';
const RATE = 'EventsQc.test_event_rate @ events';

/** With E2E_SHOTS=<folder>, saves a screenshot of the page as insights-<name>.png there. */
async function shot(page, name) {
  const folder = process.env.E2E_SHOTS;
  if (!folder) return;
  mkdirSync(folder, { recursive: true });
  await page.screenshot({ path: path.join(folder, `insights-${name}.png`), fullPage: true });
}

/** The address after the app's base, e.g. `?root=…&rig=…` or `session/x?root=…`. */
const route = page => page.url().replace(/^https?:\/\/[^/]+\//, '');

describe('insights', () => {
  let browser;
  before(async () => { browser = await launch(); });
  after(async () => { await browser.close(); });

  it('the header links to the insights, whose tabs keep the filters', async () => {
    const { page, context, problems } = await openApp(browser, `?${ROOT}&rig=rig-03`);
    await page.click('header.top nav a.nav-insights');
    await page.waitForSelector('.rig-health table.heat', { timeout: 90000 });
    assert.match(route(page), /^insights\?root=fixtures%2Finsights%2F&range=all&rig=rig-03$/);
    assert.equal(await page.getAttribute('header.top nav a.nav-insights', 'class'), 'nav-insights active');
    assert.equal(await page.textContent('.tabs .tab[aria-current="page"]'), 'Rig health');
    assert.equal(await page.getAttribute('.tabs .tab:text("Releases")', 'href'), `insights/versions?${ROOT_Q}&rig=rig-03`);
    // the filter bar is the matrix's, without the matrix-only "only rows with failures"
    assert.deepEqual(await page.$$eval('.chips .chip-label', els => els.map(e => e.textContent)), ['rig: rig-03']);
    assert.equal(await page.locator('.filters input.failing').count(), 0);
    assert.deepEqual(problems, []);
    await context.close();
  });

  it('rig health: a heatmap of every rig by week, worst newest week first, a cell opening the matrix', async () => {
    const { page, context, problems } = await openApp(browser, `insights/rigs?${ROOT}`, { wait: READY });
    assert.equal(await page.locator('table.heat tbody th.rig').count(), 34);
    assert.equal(await page.locator('table.heat thead th.wk').count(), 10);
    assert.match(await page.textContent('.rig-health .i-cap'), /^From 210 sessions on 34 rigs over 10 weeks\./);
    assert.match(await page.textContent('.rig-health .zone-note'), /^Week boundaries use your browser's current time zone, UTC\+00:00\./);
    // rows by the newest week's failing share: rigs failing that week first, rigs without a session that week last
    const first = await page.$$eval('.heat a', els => els.map(e => e.getAttribute('aria-label')));
    assert.ok(first.length > 34);
    assert.equal(await page.locator('.as-table table tbody tr').count(), 34);
    // the cell text works on focus too (the tip follows keyboard focus)
    const cell = page.locator('.heat a[aria-label^="rig-03, week of 2026-10-12"]');
    assert.match(await cell.getAttribute('aria-label'), /1 of 1 sessions failing \(100%\)/);
    await cell.focus();
    await page.waitForSelector('#cell-tip:not([hidden])');
    assert.match(await page.textContent('#cell-tip'), /rig-03, week of 2026-10-12/);
    await shot(page, 'rigs');

    await cell.click();
    await waitForColumns(page, 1);
    assert.equal(route(page), `?${ROOT_D}&from=2026-10-12&to=2026-10-18&rig=rig-03&failing=1`);
    const shown = await columns(page);
    assert.equal(shown.length, 1);
    assert.match(shown[0], /^10-14 /);
    assert.deepEqual(problems, []);
    await context.close();
  });

  it('rig health counts by day over a range of a month or less', async () => {
    const { page, context } = await openApp(browser, `insights/rigs?${ROOT}&from=2026-11-01&to=2026-11-15`, { wait: READY });
    assert.equal(await page.locator('table.heat thead th.wk').count(), 15);
    assert.match(await page.textContent('.rig-health .i-legend'), /per day/);
    assert.match(await page.textContent('.rig-health .zone-note'), /^Day boundaries/);
    await context.close();
  });

  it('says what to do when no session matches', async () => {
    const { page, context } = await openApp(browser, `insights/rigs?${ROOT}&rig=nope`, { wait: READY });
    assert.match(await page.textContent('.rig-health .empty'), /No sessions match these filters\. Remove a filter chip/);
    await context.close();
  });

  it('checks that fail together: a clustered key matrix, a cell opening the sessions where both failed', async () => {
    const { page, context, problems } = await openApp(browser, `insights/cofail?${ROOT}`, { wait: READY });
    // the label's own text, without its <title> (the full key)
    const labels = await page.$$eval('.cofail-grid .row-label', els => els.map(e =>
      [...e.childNodes].filter(n => n.nodeType === Node.TEXT_NODE).map(n => n.textContent).join('').trim()));
    // the two event checks that fail together sit together, first
    assert.deepEqual(labels.slice(0, 2), ['Register errors', 'Parse events']);
    assert.equal(labels.length, 5);
    assert.equal(await page.locator('.cofail-grid .row-label title').first().textContent(), REGISTER);
    assert.match(await page.textContent('.cofail .i-cap'), /^From all 210 sessions in the filter: the 5 checks failing in the most sessions \(at most 25\)\./);
    assert.equal(await page.textContent('.cofail-grid .cf-n >> nth=0'), '52');

    const cell = page.locator(`.cofail-grid a[aria-label^="Of 52 sessions failing ${REGISTER},"][aria-label*="also failed ${PARSE}"]`);
    assert.match(await cell.getAttribute('aria-label'), /49 also failed .* \(94%\)/);
    await shot(page, 'cofail');
    await cell.click();
    await waitForColumns(page, 49, 90000);
    const url = route(page);
    assert.match(url, /^\?root=fixtures%2Finsights%2F&range=all&session=rig-02_300014_2026-11-15_209&session=/);
    assert.match(url, /&failing=1$/);
    assert.equal((url.match(/session=/g) || []).length, 49);
    // only failing rows, and both checks fail in every column
    for (const key of [PARSE, REGISTER]) {
      const statuses = await page.$$eval(`tr.check[data-key="${key}"] td.cell`, tds => tds.map(td => td.dataset.status));
      assert.ok(statuses.every(s => s === 'failed' || s === 'error'), key);
    }
    assert.deepEqual(problems, []);
    await context.close();
  });

  it('subject timeline: one row per subject, newest first, the unknown subject last, a mark opening its session', async () => {
    const { page, context, problems } = await openApp(browser, `insights/subjects?${ROOT}`, { wait: READY });
    const subjects = await page.$$eval('.tl-chart .tl-subject', els => els.map(e => e.textContent));
    assert.equal(subjects.length, 25);
    assert.deepEqual(subjects.slice(0, 3), ['300014', '300009', '300004']);
    assert.equal(subjects.at(-1), 'unknown subject');
    assert.equal(await page.locator('.tl-chart a').count(), 210);
    assert.match(await page.textContent('.subjects .i-cap'), /^Subjects 1–25 of 25, the one with the newest session first\./);
    // a mark uses the matrix's symbol and colour of the session's worst status
    const mark = page.locator('.tl-chart a[aria-label*="rig-02_300014_2026-11-15_209"] text');
    assert.match(await mark.getAttribute('class'), /tl-dot s-(passed|warning|failed|error)/);
    await shot(page, 'subjects');
    await mark.click();
    await page.waitForSelector('.session-page h1', { timeout: 90000 });
    assert.equal(route(page), `session/rig-02_300014_2026-11-15_209?${ROOT_Q}`);
    assert.deepEqual(problems, []);
    await context.close();
  });

  it('subject timeline: the subject chip works as a search', async () => {
    const { page, context } = await openApp(browser, `insights/subjects?${ROOT}`, { wait: READY });
    await page.fill('#session-search', 'subject:300009');
    await page.press('#session-search', 'ArrowDown');
    await page.press('#session-search', 'Enter');
    await page.waitForFunction(() => document.querySelectorAll('.tl-chart .tl-subject').length === 1);
    assert.match(route(page), /^insights\/subjects\?root=fixtures%2Finsights%2F&range=all&subject=300009$/);
    assert.equal(await page.locator('.tl-chart a').count(), 9);
    await context.close();
  });

  it('releases: a line per contract version, the checks that rose most, and the toggle to contraqctor versions', async () => {
    const { page, context, problems } = await openApp(browser, `insights/versions?${ROOT}`, { wait: READY });
    assert.equal(await page.locator('.v-chart path.v-line').count(), 2);
    assert.deepEqual(await page.$$eval('.v-table', els => els.map(e => e.dataset.version)), ['1.0.0', '2.0.0']);
    assert.match(await page.textContent('.v-table[data-version="1.0.0"]'), /first version shown/);
    const rises = await page.$$eval('.v-table[data-version="2.0.0"] .rises a', els => els.map(e => e.getAttribute('title')));
    assert.equal(rises.length, 5);
    assert.equal(rises[0], PARSE);
    // weeks without sessions of a version have no point: ten weeks, five per version
    assert.equal(await page.locator('.v-chart circle.pt').count(), 10);
    await shot(page, 'versions');

    const point = page.locator('.v-chart a[aria-label^="contract 2.0.0, week of 2026-10-12"]');
    await point.click();
    await page.waitForSelector('table.matrix', { timeout: 90000 });
    assert.equal(route(page), `?${ROOT_D}&from=2026-10-12&to=2026-10-18&contract=2.0.0&failing=1`);

    await page.goto(page.url().replace(/\?.*$/, '') + `insights/versions?${ROOT}`);
    await page.waitForSelector('.v-chart svg', { timeout: 90000 });
    await page.click('.versions button[data-by="contraqctor"]');
    await page.waitForFunction(() => /by=contraqctor/.test(location.search) && document.querySelector('.v-table[data-version="0.6.0"]'));
    assert.deepEqual(await page.$$eval('.v-table', els => els.map(e => e.dataset.version)), ['0.6.0', '0.6.1']);
    // the grouping is kept when a filter changes
    await page.click('.presets .opt[data-range="30d"]');
    await page.waitForFunction(() => /range=30d/.test(location.search));
    assert.match(page.url(), /by=contraqctor/);
    assert.deepEqual(problems, []);
    await context.close();
  });

  it('the check page: metric with its expected range, out-of-range points, a rig picker past eight rigs, and the rigs compared', async () => {
    const { page, context, problems } = await openApp(browser, `test?key=${encodeURIComponent(RATE)}&${ROOT}`, { wait: TEST_READY });
    const chart = '.metrics-panel .chart[data-metric="rate_hz"]';
    assert.ok(await page.$(`${chart} svg rect.band`));
    assert.match(await page.textContent(`${chart} figcaption`), /Expected 26 – 34 Hz \(the newest range\)[\s\S]*\d+ outside the newest range/);
    const outside = await page.locator(`${chart} svg .pt.out`).count();
    assert.ok(outside > 0);
    // 34 rigs: no rig colours, a picker highlights one
    assert.match(await page.textContent(`${chart} .legend`), /34 rigs/);
    await page.fill('#rig-pick', 'rig-05');
    await page.press('#rig-pick', 'Enter');
    await page.waitForSelector(`${chart} .legend .hl-rig`);
    assert.equal(await page.locator(`${chart} svg a[data-rig="rig-05"] .pt.dim`).count(), 0);
    assert.ok(await page.locator(`${chart} svg a[data-rig="rig-01"] .pt.dim`).count() > 0);

    // view 6: 34 rigs, so the 15 furthest from the overall median, sorted by median
    const spread = '.spread[data-metric="rate_hz"]';
    const rigs = await page.$$eval(`${spread} .rig-name`, els => els.map(e => e.textContent));
    assert.equal(rigs.length, 15);
    assert.equal(rigs.at(-1), 'rig-05');
    assert.match(await page.textContent(`${spread} .c-note`), /15 of 34 rigs: the 15 furthest from the overall median/);
    assert.ok(await page.$(`${spread} svg rect.band`));
    await shot(page, 'check');
    await page.click(`${spread} a[aria-label^="rig-05,"]`);
    await page.waitForSelector('table.matrix', { timeout: 90000 });
    assert.equal(route(page), `?${ROOT_Q}&rig=rig-05`);
    assert.deepEqual(problems, []);
    await context.close();
  });

  it('a rig picked in the filter is shown in the rig comparison', async () => {
    const { page, context } = await openApp(browser, `test?key=${encodeURIComponent(RATE)}&${ROOT}&rig=rig-01&rig=rig-02`, { wait: TEST_READY });
    // two rigs: points coloured by rig, no picker
    assert.equal(await page.locator('#rig-pick').count(), 0);
    assert.deepEqual(await page.$$eval('.spread[data-metric="rate_hz"] .rig-name', els => els.map(e => e.textContent).sort()), ['rig-01', 'rig-02']);
    await context.close();
  });
});
