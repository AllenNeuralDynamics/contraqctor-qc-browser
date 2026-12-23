import { describe, it, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync } from 'node:fs';
import path from 'node:path';
import { launch, openApp, appUrl, FIXTURES } from '../helpers.mjs';

const PARSE = 'EventsQc.test_parse_events @ events';
const CAMERA = 'CameraQc.test_frame_rate @ cameras[*]';
const GLYPH = { failed: '✕', error: '‼', warning: '!', passed: '✓', skipped: '•', none: '–' };

/** With E2E_SHOTS=<folder>, saves a screenshot of the page as insights-<name>.png there. */
async function shot(page, name) {
  const folder = process.env.E2E_SHOTS;
  if (!folder) return;
  mkdirSync(folder, { recursive: true });
  await page.screenshot({ path: path.join(folder, `insights-${name}.png`), fullPage: true });
}

/** The address after the app's base. */
const route = page => page.url().replace(/^https?:\/\/[^/]+\//, '');

const GRID = '.compare-page table.compare-grid';
const READY = `${GRID}, .compare-page .msg.error`;

/** The session ids of the grid's columns, left to right. */
const heads = page => page.$$eval(`${GRID} thead th.sess`, els => els.map(e => e.dataset.session));

/** A row's cells: [status, changed, glyph] per session. */
const cells = (page, key, instance) =>
  page.$$eval(`${GRID} tbody tr[data-key="${key}"]${instance ? `[data-instance="${instance}"]` : ':not([data-instance])'} td.st`,
    els => els.map(e => [e.dataset.status, e.classList.contains('changed'), e.querySelector('[aria-hidden="true"]').textContent.trim()]));

describe('compare sessions', () => {
  let browser;
  before(async () => { browser = await launch(); });
  after(async () => { await browser.close(); });

  const ROOT_R = `root=${FIXTURES}`;
  const ROOT_ESCAPED = `root=${encodeURIComponent(FIXTURES)}`;
  const A = 'rig-a_100001_2026-01-05', B = 'rig-a_100002_2026-01-06', C = 'rig-b_100001_2026-01-07';

  it('three sessions: the reference first, checks by stream, only the rows that differ until asked for', async () => {
    const { page, context, problems } = await openApp(browser, `compare?ref=${A}&s=${B}&s=${C}&${ROOT_R}`, { wait: READY });
    assert.deepEqual(await heads(page), [A, B, C]);
    assert.equal(await page.innerText(`${GRID} thead th.sess.ref .ref-label`), 'Reference');
    assert.equal(await page.locator(`${GRID} thead .ref-label`).count(), 1);
    const first = await page.innerText(`${GRID} thead th.sess[data-session="${A}"]`);
    assert.match(first, /100001/);
    assert.match(first, /rig-a/);
    assert.match(first, /2026-01-05/);
    assert.equal(await page.getAttribute(`${GRID} thead th.sess[data-session="${B}"] a.sid`, 'href'), `session/${B}?${ROOT_ESCAPED}`);

    // grouped and named as on the session page
    const groups = await page.$$eval(`${GRID} tbody.cgroup .gh .name`, els => els.map(e => e.textContent));
    assert.ok(groups.length > 0 && groups.every(g => ['Behavior', 'Cameras', 'Session', 'No group'].includes(g)), groups.join());

    // by default only rows where a session differs from the reference
    assert.equal(await page.locator(`${GRID} tbody tr.same`).count(), 0);
    const parse = await cells(page, PARSE);
    assert.deepEqual(parse.slice(0, 2), [['error', false, '‼'], ['passed', true, '✓']]);
    const side = await cells(page, CAMERA, 'SideCamera');
    assert.deepEqual(side.slice(0, 2), [['passed', false, '✓'], ['failed', true, '✕']]);
    // every cell shows its status glyph, the reference's never differs, a differing cell is marked
    const all = await page.$$eval(`${GRID} tbody tr:not(.gh)`, trs => trs.map(r => [...r.querySelectorAll('td.st')].map(c => [c.dataset.status, c.classList.contains('changed'), c.querySelector('[aria-hidden="true"]').textContent.trim()])));
    for (const row of all) {
      assert.equal(row.length, 3);
      assert.equal(row[0][1], false);
      for (const [status, changed, text] of row) assert.equal(text, GLYPH[status]);
      assert.ok(row.slice(1).some(([status, changed]) => changed && status !== row[0][0]));
      for (const [status, changed] of row.slice(1)) assert.equal(changed, status !== row[0][0]);
    }

    // the unchanged rows on request, then hidden again
    const shown = all.length;
    assert.match(await page.innerText('button.show-unchanged'), /^Show \d+ unchanged$/);
    await page.click('button.show-unchanged');
    await page.waitForFunction(n => document.querySelectorAll('table.compare-grid tbody tr:not(.gh)').length > n, shown);
    assert.ok(await page.locator(`${GRID} tbody tr.same`).count() > 0);
    await shot(page, 'compare');
    await page.click('button.hide-unchanged');
    await page.waitForFunction(() => document.querySelectorAll('table.compare-grid tbody tr.same').length === 0);
    assert.deepEqual(problems, []);
    await context.close();
  });

  it('making another session the reference compares with it, and removing one keeps the others', async () => {
    const { page, context, problems } = await openApp(browser, `compare?ref=${A}&s=${B}&s=${C}&${ROOT_R}`, { wait: READY });
    await page.click(`.compare-list li[data-session="${B}"] .make-ref`);
    await page.waitForFunction(id => document.querySelector('table.compare-grid thead th.sess')?.dataset.session === id, B);
    assert.equal(route(page), `compare?ref=${B}&s=${A}&s=${C}&${ROOT_ESCAPED}`);
    assert.deepEqual(await heads(page), [B, A, C]);
    assert.deepEqual((await cells(page, PARSE)).slice(0, 2), [['passed', false, '✓'], ['error', true, '‼']]);
    assert.equal(await page.innerText('.compare-list li.ref .sid'), B);

    await page.click(`.compare-list li[data-session="${C}"] .remove`);
    await page.waitForFunction(() => document.querySelectorAll('table.compare-grid thead th.sess').length === 2);
    assert.equal(route(page), `compare?ref=${B}&s=${A}&${ROOT_ESCAPED}`);
    // removing the reference makes the next session the reference, and one session is not a comparison
    await page.click(`.compare-list li[data-session="${B}"] .remove`);
    await page.waitForSelector('.compare-page .state.empty');
    assert.equal(route(page), `compare?ref=${A}&${ROOT_ESCAPED}`);
    assert.match(await page.textContent('.compare-page .state.empty'), /Pick another session/);
    assert.deepEqual(problems, []);
    await context.close();
  });

  it('making another session the reference while the sessions are still being read shows the new order once read', async () => {
    // two sessions read first, so the cache's views and the session search are ready
    const context = await browser.newContext({ timezoneId: 'UTC' });
    // the cache's parts are in memory once loaded, so hold the queries for results instead, once asked to
    await context.addInitScript(() => {
      let bridge;
      Object.defineProperty(window, 'qcDuckDb', {
        configurable: true,
        get: () => bridge,
        set: real => {
          bridge = { ...real, query: async sql => {
            if (window.qcHold && /FROM results/.test(sql)) { window.qcArrived(); await window.qcHold; }
            return real.query(sql);
          } };
        },
      });
    });
    const page = await context.newPage();
    const problems = [];
    page.on('pageerror', e => problems.push('pageerror: ' + e.message));
    await page.goto(appUrl() + `compare?ref=${A}&s=${B}&${ROOT_R}`);
    await page.waitForSelector(READY, { timeout: 90000 });
    await page.evaluate(() => {
      window.qcReached = new Promise(resolve => { window.qcArrived = resolve; });
      window.qcHold = new Promise(resolve => { window.qcRelease = resolve; });
    });
    const release = () => page.evaluate(() => window.qcRelease());
    const reached = page.evaluate(() => window.qcReached);
    await page.fill('#pick-add', 'rig-b');
    await page.waitForSelector('#pick-add-list [role=option]');
    await page.press('#pick-add', 'ArrowDown');
    await page.press('#pick-add', 'Enter');
    await Promise.race([reached, new Promise((_, reject) => setTimeout(() => reject(new Error('the results were not queried again')), 30000))]);
    assert.equal(await page.locator('.compare-page .state.loading').count(), 1);
    await page.click(`.compare-list li[data-session="${C}"] .make-ref`);
    await page.waitForFunction(id => decodeURIComponent(location.search).startsWith(`?ref=${id}&`), C);
    assert.equal(await page.locator('.compare-page .state.loading').count(), 1, 'still reading, nothing built from other rows');
    await release();
    await page.waitForSelector(GRID, { timeout: 90000 });
    assert.deepEqual(await heads(page), [C, A, B]);
    assert.equal(await page.locator('#blazor-error-ui').isVisible(), false);
    assert.deepEqual(problems, []);
    await context.close();
  });

  it('a check missing from a session is announced, and a changed cell is marked by a bar as well as a tint', async () => {
    const { page, context } = await openApp(browser, `compare?ref=${A}&s=${C}&${ROOT_R}`, { wait: READY });
    const absent = page.locator(`${GRID} td.st[data-status="none"] .absent`).first();
    assert.match(await absent.locator('.sr-only').textContent(), /not in this session/);
    const bar = await page.$eval(`${GRID} td.st.changed`, e => getComputedStyle(e, '::before').width);
    assert.equal(bar, '3px');
    await context.close();
  });

  it('an old two-session link still opens, the first session as the reference', async () => {
    const { page, context } = await openApp(browser, `compare?a=${A}&b=${B}&${ROOT_R}`, { wait: READY });
    assert.deepEqual(await heads(page), [A, B]);
    assert.deepEqual(await cells(page, PARSE), [['error', false, '‼'], ['passed', true, '✓']]);
    await context.close();
  });

  it('ticked matrix columns open the comparison, the first ticked as the reference', async () => {
    const { page, context } = await openApp(browser, `?${ROOT_R}&range=all`);
    const picks = page.locator('table.matrix thead th.col input.pick');
    await picks.nth(2).check();
    assert.match(await page.textContent('.compare-picked'), /tick another column/);
    await picks.nth(1).check();
    await picks.nth(0).check();
    assert.match(await page.textContent('.compare-go'), /Compare the 3 picked sessions/);
    await page.click('.compare-go');
    await page.waitForSelector(GRID, { timeout: 90000 });
    assert.equal(route(page), `compare?ref=${A}&s=${B}&s=${C}&${ROOT_ESCAPED}`);
    await context.close();
  });

  it('"compare with…" on a session page makes it the reference, then the session search adds others', async () => {
    const { page, context } = await openApp(browser, `session/${A}?${ROOT_R}`, { wait: '.session-page .result, .session-page .all-passed' });
    await page.click('.session-meta .compare-with');
    await page.waitForSelector('.compare-page #pick-add');
    assert.match(route(page), new RegExp(`^compare\\?ref=${A}&root=`));
    assert.match(await page.textContent('.compare-page .empty'), /Pick another session/);
    assert.equal(await page.innerText('.compare-list li.ref .sid'), A);
    const add = async term => {
      await page.fill('#pick-add', term);
      await page.waitForSelector('#pick-add-list [role=option]');
      await page.press('#pick-add', 'ArrowDown');
      await page.press('#pick-add', 'Enter');
    };
    await add('rig-b');
    await page.waitForSelector(GRID, { timeout: 90000 });
    assert.match(route(page), new RegExp(`^compare\\?ref=${A}&s=${C}&root=`));
    await add('100002');
    await page.waitForFunction(() => document.querySelectorAll('table.compare-grid thead th.sess').length === 3);
    assert.deepEqual(await heads(page), [A, C, B]);
    await context.close();
  });
});
