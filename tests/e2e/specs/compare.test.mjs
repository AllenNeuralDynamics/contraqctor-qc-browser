import { describe, it, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync } from 'node:fs';
import path from 'node:path';
import { launch, openApp, FIXTURES } from '../helpers.mjs';

const PARSE = 'EventsQc.test_parse_events @ events';

/** With E2E_SHOTS=<folder>, saves a screenshot of the page as insights-<name>.png there. */
async function shot(page, name) {
  const folder = process.env.E2E_SHOTS;
  if (!folder) return;
  mkdirSync(folder, { recursive: true });
  await page.screenshot({ path: path.join(folder, `insights-${name}.png`), fullPage: true });
}

/** The address after the app's base. */
const route = page => page.url().replace(/^https?:\/\/[^/]+\//, '');

describe('compare two sessions', () => {
  let browser;
  before(async () => { browser = await launch(); });
  after(async () => { await browser.close(); });

  const ROOT_R = `root=${FIXTURES}`;
  const A = 'rig-a_100001_2026-01-05', B = 'rig-a_100002_2026-01-06';

  it('shows the metadata side by side and the checks whose status changed, worst first', async () => {
    const { page, context, problems } = await openApp(browser, `compare?a=${A}&b=${B}&${ROOT_R}`, { wait: '.compare-page table.status-diff, .compare-page .msg.error' });
    const meta = await page.$$eval('.compare-meta tbody tr', trs => trs.map(r => [...r.cells].map(c => c.textContent.trim())));
    assert.deepEqual(meta.find(r => r[0] === 'Subject'), ['Subject', '100001', '100002']);
    assert.deepEqual(meta.find(r => r[0] === 'Experimenter'), ['Experimenter', 'Ada Example', 'Bo Sample']);
    assert.equal(await page.getAttribute('.compare-meta tr[data-field="rig"]', 'class'), null);
    assert.equal(await page.getAttribute('.compare-meta tr[data-field="subject"]', 'class'), 'differs');

    const changed = await page.$$eval('table.status-diff tbody tr', trs => trs.map(r => [r.dataset.key, ...[...r.cells].slice(1).map(c => c.textContent.trim())]));
    assert.deepEqual(changed[0], [PARSE, '', '‼ error', '✓ passed']);
    assert.ok(changed.some(r => r[0] === 'CameraQc.test_frame_rate @ cameras[*]' && r[1] === 'SideCamera' && r[3] === '✕ failed'));
    assert.ok(changed.every(r => r[2] !== r[3]));
    // unchanged checks are hidden until asked for
    await page.check('.show-unchanged');
    await page.waitForFunction(n => document.querySelectorAll('table.status-diff tbody tr').length > n, changed.length);
    assert.ok(await page.locator('table.status-diff tr.same').count() > 0);
    await shot(page, 'compare');
    assert.deepEqual(problems, []);
    await context.close();
  });

  it('two ticked matrix columns open the comparison', async () => {
    const { page, context } = await openApp(browser, `?${ROOT_R}`);
    const picks = page.locator('table.matrix thead th.col input.pick');
    await picks.nth(2).check();
    assert.match(await page.textContent('.compare-picked'), /tick another column/);
    await picks.nth(1).check();
    await page.click('.compare-go');
    await page.waitForSelector('.compare-page table.status-diff', { timeout: 90000 });
    assert.equal(route(page), `compare?a=${A}&b=${B}&${ROOT_R.replace('/', '%2F').replace('/', '%2F')}`);
    await context.close();
  });

  it('"compare with…" on a session page, then the session search picks the other', async () => {
    const { page, context } = await openApp(browser, `session/${A}?${ROOT_R}`, { wait: '.session-page .result, .session-page .all-passed' });
    await page.click('.session-meta .compare-with');
    await page.waitForSelector('.compare-page #pick-b');
    assert.match(await page.textContent('.compare-page .empty'), /Pick a second session/);
    await page.fill('#pick-b', 'rig-b');
    await page.waitForSelector('#pick-b-list [role=option]');
    await page.press('#pick-b', 'ArrowDown');
    await page.press('#pick-b', 'Enter');
    await page.waitForSelector('.compare-page table.status-diff', { timeout: 90000 });
    assert.match(route(page), new RegExp(`^compare\\?a=${A}&b=rig-b_100001_2026-01-07&root=`));
    await context.close();
  });
});
