import { describe, it, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { launch, openApp, waitForColumns, FIXTURES } from '../helpers.mjs';

const ROOT = `?root=${FIXTURES}`;
const BOX = '#session-search';
const groups = page => page.$$eval('#search-list .suggest-head', els => els.map(e => e.textContent));

describe('settings menu', () => {
  let browser;
  before(async () => { browser = await launch(); });
  after(async () => { await browser.close(); });

  it('ctrl k focuses the search with session: typed', async () => {
    const { page, context } = await openApp(browser, ROOT);
    await page.press('body', 'Control+k');
    await page.waitForFunction(sel => document.activeElement === document.querySelector(sel), BOX);
    assert.equal(await page.inputValue(BOX), 'session:');
    assert.deepEqual(await groups(page), ['Session']);
    assert.equal(await page.textContent('#find-session'), 'find session · ctrl k');
    await context.close();
  });

  it('find session from another page goes to the matrix with the search focused', async () => {
    const { page, context } = await openApp(browser, `session/rig-a_100001_2026-01-05${ROOT}`, { wait: '.session-page .result, .session-page .all-passed' });
    await page.click('#find-session');
    await page.waitForSelector('table.matrix', { timeout: 90000 });
    await page.waitForFunction(sel => document.activeElement === document.querySelector(sel), BOX);
    assert.equal(await page.inputValue(BOX), 'session:');
    await context.close();
  });

  it('opens agent settings and the data source, which reloads the cache', async () => {
    const { page, context, problems } = await openApp(browser, ROOT);
    await page.click('.settings-btn');
    assert.equal(await page.getAttribute('.settings-btn', 'aria-expanded'), 'true');
    assert.deepEqual(
      await page.$$eval('#settings-menu [role=menuitem] b', els => els.map(e => e.textContent)),
      ['agent settings', 'data source']);
    await page.click('#settings-agent');
    await page.waitForSelector('.agent .agent-settings');
    assert.equal(await page.locator('#settings-menu').count(), 0);

    await page.click('.settings-btn');
    await page.click('#settings-data');
    await page.waitForSelector('#data-source');
    assert.match(await page.textContent('#data-source .manifest-uri'), /fixtures\/results\/cache\/manifest\.json$/);
    assert.match(await page.textContent('#data-source .updated'), /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/);
    let reads = 0;
    page.on('request', r => { if (r.url().endsWith('/cache/manifest.json')) reads++; });
    await page.click('#data-source button.reload');
    await page.waitForFunction(() => !document.querySelector('#data-source button.reload')?.disabled);
    assert.ok(reads >= 1, 'the manifest was read again');
    await waitForColumns(page, 3);
    await page.keyboard.press('Escape');
    assert.deepEqual(problems, []);
    await context.close();
  });
});
