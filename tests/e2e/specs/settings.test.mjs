import { describe, it, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { appUrl, launch, openApp, waitForColumns, FIXTURES } from '../helpers.mjs';

const ROOT = `?root=${FIXTURES}&range=all`;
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
    assert.match(await page.innerText('#find-session'), /^Find a session\s+Ctrl K$/);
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
    const { page, context, problems } = await openApp(browser, ROOT, { viewport: { width: 1200, height: 768 } });
    // the data root is not in the header until the data source is opened
    assert.equal(await page.locator('.data-root').count(), 0);
    await page.click('.settings-btn');
    assert.equal(await page.getAttribute('.settings-btn', 'aria-expanded'), 'true');
    assert.deepEqual(
      await page.$$eval('#settings-menu [role=menuitem] b', els => els.map(e => e.textContent)),
      ['Chat settings', 'Data source']);
    await page.click('#settings-agent');
    await page.waitForSelector('.agent .agent-settings');
    assert.equal(await page.locator('#settings-menu').count(), 0);

    await page.click('.settings-btn');
    await page.click('#settings-data');
    await page.waitForSelector('#data-source');
    // the data root lives here, not in the header
    assert.match(await page.textContent('#data-source .data-root'), /fixtures\/results\/$/);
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

  it('switches caches from the pipeline selector and shows the selected build', async () => {
    const context = await browser.newContext();
    try {
      await context.route('**/pipelines.json', route => route.fulfill({ json: [
        { id: 'AindVrForaging', root: FIXTURES },
        { id: 'AindPhysioFip', root: 'fip/' },
      ] }));
      await context.route('**/fip/cache/manifest.json', route => route.fulfill({ json: { format_version: 1 } }));
      const commit = '5476f4616d4ebc23c80b6bc2550185eec98db6a4';
      await context.route('**/fip/cache/pipeline.json', route => route.fulfill({ json: {
        id: 'AindPhysioFip', name: 'FIP', package: 'aind-physiology-fip', version: '0.6.0', commit,
      } }));
      const page = await context.newPage();
      await page.goto(appUrl() + ROOT);
      await waitForColumns(page, 3);
      const picker = page.getByLabel('Pipeline', { exact: true });
      assert.equal(await picker.inputValue(), 'AindVrForaging');
      const root = new URL('fip/', appUrl()).href;
      await Promise.all([
        page.waitForResponse(response => response.url() === root + 'cache/manifest.json'),
        picker.selectOption({ label: 'AindPhysioFip' }),
      ]);
      assert.equal(new URL(page.url()).searchParams.get('root'), root);
      assert.equal(await picker.inputValue(), 'AindPhysioFip');
      await page.click('.settings-btn');
      await page.click('#settings-data');
      await page.getByText(commit, { exact: true }).waitFor();
      await page.locator('#data-source').getByText('AindPhysioFip', { exact: true }).waitFor();
      assert.match(await page.locator('#data-source').innerText(), /aind-physiology-fip 0\.6\.0/);
    } finally {
      await context.close();
    }
  });
});
