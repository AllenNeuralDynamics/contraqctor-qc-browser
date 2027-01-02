import { describe, it, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { launch, openApp, FIXTURES } from '../helpers.mjs';

const ROOT = `root=${encodeURIComponent(FIXTURES)}&range=all`;
const SESSION = 'rig-a_100002_2026-01-06';
const RATE = 'EventsQc.test_event_rate @ events';
const PLOT = 'EventsQc.test_event_plot @ events';
const REGISTER = 'EventsQc.test_register_errors @ events';
const CAMERA = 'CameraQc.test_frame_rate @ cameras[*]';
const RESULTS_JSON = `**/fixtures/results/${SESSION}/results.json`;
const SESSION_READY = '.session-page .result, .session-page .all-passed, .session-page .msg.error';
const ALL = 'passed=show&';
const TEST_READY = '.test-page .charts, .test-page .failing-panel, .test-page .empty:not(.loading), .test-page .msg.error';

const sessionUrl = (id, extra = '') => `session/${encodeURIComponent(id)}?${extra}${ROOT}`;
const testUrl = (key, extra = '') => `test?key=${encodeURIComponent(key)}&${extra}${ROOT}`;

/** Serves a changed copy of the session's results.json. */
async function patchResults(page, change) {
  await page.route(RESULTS_JSON, async route => {
    const response = await route.fetch();
    const results = await response.json();
    change(results);
    await route.fulfill({ response, body: JSON.stringify(results) });
  });
}

describe('session page', () => {
  let browser;
  before(async () => { browser = await launch(); });
  after(async () => { await browser.close(); });

  it('shows the header, the verdict, the results by group with readable names, and an image for the PNG', async () => {
    const { page, context, problems } = await openApp(browser, sessionUrl(SESSION, ALL), { wait: SESSION_READY });
    assert.equal(await page.textContent('h1'), SESSION);
    const header = await page.innerText('.session-meta');
    assert.match(header, /100002/);
    assert.match(header, /rig-a/);
    assert.match(header, /Bo Sample/);
    assert.match(await page.innerText('.verdict'), /^2 problems: ✕ 1 failed, ! 1 warning$/);

    // versions and details are one click away
    assert.equal(await page.$('#session-details'), null);
    await page.click('button.details-toggle');
    assert.match(await page.innerText('#session-details'), /ExampleDataset 1\.0\.0/);

    const tests = await page.$$eval('.result .test', els => els.map(e => [e.dataset.test, e.textContent]));
    for (const [raw, name] of [['test_event_rate', 'Event rate'], ['test_event_plot', 'Event plot'], ['test_register_errors', 'Register errors'],
      ['test_frame_rate', 'Frame rate'], ['test_session_duration', 'Session duration']]) {
      assert.ok(tests.some(([r, n]) => r === raw && n === name), `${raw} as ${name} in ${tests}`);
    }
    assert.deepEqual(await page.$$eval('.group > h2 .name', els => els.map(e => e.textContent)), ['Behavior', 'Cameras', 'Session']);

    const img = page.locator(`.result[data-key="${PLOT}"] img`);
    assert.match(await img.getAttribute('src'), /\/fixtures\/results\/rig-a_100002_2026-01-06\/assets\/Behavior\.test_event_plot\.asset\.png$/);
    assert.equal(await img.getAttribute('loading'), 'lazy');

    // with more than one problem every row starts collapsed, and opens on a click
    assert.equal(await page.$eval('.result.s-failed', e => e.open), false);
    assert.equal(await page.$eval(`.result[data-key="${RATE}"]`, e => e.open), false);
    await page.click('.result.s-failed > summary');
    assert.equal(await page.$eval('.result.s-failed', e => e.open), true);
    assert.deepEqual(problems, []);
    await context.close();
  });

  it('shows the metrics with their unit and range, and tables as HTML tables', async () => {
    const { page, context } = await openApp(browser, sessionUrl(SESSION, ALL), { wait: SESSION_READY });
    const metrics = await page.$$eval(`.result[data-key="${RATE}"] table.metrics tbody tr`, rows =>
      rows.map(r => [...r.cells].map(c => c.textContent.trim())));
    assert.deepEqual(metrics[0], ['rate_hz', '30', 'Hz', '25', '35']);
    assert.ok(await page.$(`.result[data-key="${REGISTER}"] table.data-table tbody tr`));
    await context.close();
  });

  it('opens, highlights and scrolls to the result of ?key=', async () => {
    const { page, context } = await openApp(browser, sessionUrl(SESSION, `key=${encodeURIComponent(RATE)}&`), { wait: SESSION_READY });
    const card = page.locator('.result.hl');
    await card.waitFor();
    assert.equal(await card.getAttribute('data-key'), RATE);
    assert.equal(await card.evaluate(e => e.open), true);
    await page.waitForFunction(() => {
      const r = document.querySelector('.result.hl').getBoundingClientRect();
      return r.top >= 0 && r.top < window.innerHeight;
    }, null, { timeout: 5000 });
    await context.close();
  });

  it('a broken artifact shows an error line naming the file, not a broken page', async () => {
    const context = await browser.newContext({ timezoneId: 'UTC' });
    const page = await context.newPage();
    await page.route('**/Behavior.test_event_plot.asset.png', r => r.fulfill({ status: 404, body: '' }));
    const { appUrl } = await import('../helpers.mjs');
    await page.goto(appUrl() + sessionUrl(SESSION, `key=${encodeURIComponent(PLOT)}&${ALL}`));
    const error = page.locator(`.result[data-key="${PLOT}"] .artifact-error`);
    await error.waitFor({ timeout: 90000 });
    assert.match(await error.innerText(), /assets\/Behavior\.test_event_plot\.asset\.png/);
    assert.ok((await page.$$('.result')).length >= 9);
    await context.close();
  });

  it('shows each artifact by media type, data and errors, and a notice for another format version', async () => {
    const context = await browser.newContext({ timezoneId: 'UTC' });
    const page = await context.newPage();
    const problems = [];
    page.on('pageerror', e => problems.push(e.message));
    await patchResults(page, results => {
      results.format_version = 2;
      const plot = results.results.find(r => r.key === PLOT);
      plot.artifacts.push(
        { name: 'log', codec: 'text', media_type: 'text/plain', path: 'assets/log.txt' },
        { name: 'table', codec: 'csv', media_type: 'text/csv', path: 'assets/table.csv' },
        { name: 'page', codec: 'html', media_type: 'text/html', path: 'assets/page.html' },
        { name: 'blob', codec: 'bin', media_type: 'application/octet-stream', path: 'assets/blob.bin' },
        { name: 'gone', codec: 'json', media_type: 'application/json', path: 'assets/gone.json' },
        { name: 'escape', codec: 'png', media_type: 'image/png', path: '../../secret.png' },
        { name: 'vector', codec: 'svg', media_type: 'image/svg+xml', path: 'assets/pic.svg' });
      plot.data = { trials: [1, 2, 3], note: '<b>not bold</b>' };
      const rate = results.results.find(r => r.key === RATE);
      rate.status = 'error';
      rate.error = { type: 'ValueError', message: 'bad <input>', traceback: 'Traceback (most recent call last):\n  File "x.py"' };
    });
    const files = {
      'log.txt': ['text/plain', 'line one\n<script>alert(1)</script>'],
      'table.csv': ['text/csv', 'a,b\n1,"x, y"\n2,z\n'],
      'page.html': ['text/html', '<p id="inside">hello</p><script>parent.document.title = "pwned"</script>'],
      'pic.svg': ['image/svg+xml', '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10"/></svg>'],
    };
    for (const [name, [type, body]] of Object.entries(files)) {
      await page.route(`**/${SESSION}/assets/${name}`, r => r.fulfill({ status: 200, contentType: type, body }));
    }
    const { appUrl } = await import('../helpers.mjs');
    await page.goto(appUrl() + sessionUrl(SESSION, `key=${encodeURIComponent(PLOT)}&`));
    await page.waitForSelector(SESSION_READY, { timeout: 90000 });
    const card = `.result[data-key="${PLOT}"]`;

    assert.match(await page.innerText('.msg.notice'), /format_version 2/);
    await page.waitForSelector(`${card} .artifact[data-name="log"] pre`);
    assert.equal(await page.textContent(`${card} .artifact[data-name="log"] pre`), 'line one\n<script>alert(1)</script>');
    await page.waitForSelector(`${card} .artifact[data-name="table"] table`);
    assert.deepEqual(
      await page.$$eval(`${card} .artifact[data-name="table"] tbody tr`, rows => rows.map(r => [...r.cells].map(c => c.textContent))),
      [['1', 'x, y'], ['2', 'z']]);
    assert.equal(await page.getAttribute(`${card} .artifact[data-name="page"] iframe`, 'sandbox'), '');
    assert.match(await page.getAttribute(`${card} .artifact[data-name="blob"] a.download`, 'href'), /assets\/blob\.bin$/);
    await page.waitForSelector(`${card} .artifact[data-name="gone"] .artifact-error`);
    assert.match(await page.innerText(`${card} .artifact[data-name="gone"] .artifact-error`), /assets\/gone\.json/);
    assert.match(await page.innerText(`${card} .artifact[data-name="escape"] .artifact-error`), /\.\.\/\.\.\/secret\.png/);
    assert.equal((await page.$$(`${card} .artifact[data-name="escape"] img`)).length, 0);
    // an SVG is shown as an image only: opened on its own it could run script on the data origin
    assert.ok(await page.$(`${card} .artifact[data-name="vector"] img`));
    // (counts, not handles: a failing assert on an ElementHandle cannot even be printed)
    assert.equal((await page.$$(`${card} .artifact[data-name="vector"] a`)).length, 0);
    assert.equal((await page.$$(`${card} .artifact[data-name="page"] a`)).length, 0);
    // the fixture's PNG artifact (named "asset") keeps its link
    assert.equal((await page.$$(`${card} .artifact[data-name="asset"] a.a-open`)).length, 1);

    // data as a JSON tree, strings escaped
    assert.match(await page.textContent(`${card} .data .json`), /trials/);
    assert.equal((await page.$$(`${card} .data b`)).length, 0);
    // the error and its collapsed traceback
    const rate = `.result[data-key="${RATE}"]`;
    await page.click(`${rate} > summary`);
    assert.match(await page.innerText(`${rate} .error-info`), /ValueError: bad <input>/);
    assert.equal(await page.$eval(`${rate} details.traceback`, e => e.open), false);
    // the html frame ran no script
    assert.notEqual(await page.title(), 'pwned');
    assert.deepEqual(problems, []);
    await context.close();
  });

  it('puts the session and rig metadata in collapsible trees under versions and details', async () => {
    const { page, context } = await openApp(browser, sessionUrl(SESSION), { wait: SESSION_READY });
    await page.click('button.details-toggle');
    const meta = await page.$$eval('.metadata > details > summary', els => els.map(e => e.textContent.trim()));
    assert.deepEqual(meta, ['Session metadata', 'Rig metadata']);
    assert.match(await page.textContent(".metadata"), /Bo Sample/);
    await context.close();
  });

  it('hides passed and skipped results by default and counts them', async () => {
    const { page, context, problems } = await openApp(browser, sessionUrl(SESSION), { wait: SESSION_READY });
    assert.match(await page.innerText('.result-filter .streams'), /^In 2 of 3 data streams$/);
    const statuses = await page.$$eval('.result', els => els.map(e => [...e.classList].find(c => c.startsWith('s-'))));
    assert.ok(statuses.length > 0);
    assert.ok(statuses.every(s => ['s-failed', 's-error', 's-warning'].includes(s)), statuses.join());
    assert.match(await page.innerText('button.show-passed'), /^Show ✓ 6 passed( and • \d+ skipped)?$/);
    assert.deepEqual(problems, []);
    await context.close();
  });

  it('showing passed results puts passed=show in the address, so a link shows everything', async () => {
    const { page, context } = await openApp(browser, sessionUrl(SESSION), { wait: SESSION_READY });
    const before = (await page.$$('.result')).length;
    await page.click('button.show-passed');
    await page.waitForFunction(n => document.querySelectorAll('.result').length > n, before);
    assert.match(page.url(), /[?&]passed=show(&|$)/);
    assert.ok(await page.$(`.result[data-key="${RATE}"]`));

    await page.reload();
    await page.waitForSelector(`.result[data-key="${RATE}"]`, { timeout: 90000 });
    await page.click('button.hide-passed');
    await page.waitForFunction(() => !/passed=show/.test(location.search));
    assert.equal((await page.$$(`.result[data-key="${RATE}"]`)).length, 0);
    await context.close();
  });

  it('a ?key= pointing at a passed result shows it while passed results are hidden', async () => {
    const { page, context } = await openApp(browser, sessionUrl(SESSION, `key=${encodeURIComponent(RATE)}&`), { wait: SESSION_READY });
    await page.waitForSelector(`.result.hl[data-key="${RATE}"]`);
    assert.ok(await page.$('button.show-passed'));
    assert.equal((await page.$$(`.result[data-key="${PLOT}"]`)).length, 0);
    await context.close();
  });

  it('when every result passed, says so in one line with a button to show them', async () => {
    const context = await browser.newContext({ timezoneId: 'UTC' });
    const page = await context.newPage();
    let total = 0;
    await patchResults(page, results => {
      for (const r of results.results) { r.status = 'passed'; r.error = null; }
      total = results.results.length;
    });
    const { appUrl } = await import('../helpers.mjs');
    await page.goto(appUrl() + sessionUrl(SESSION));
    await page.waitForSelector('.all-passed', { timeout: 90000 });
    assert.equal(await page.innerText('.all-passed'), `✓ All ${total} checks passed`);
    assert.equal((await page.$$('.result')).length, 0);
    assert.equal(await page.innerText('button.show-passed'), 'Show them');
    await page.click('button.show-passed');
    await page.waitForSelector('.result');
    assert.match(page.url(), /passed=show/);
    await context.close();
  });

  it('problems of several checks with one message are one row, "N checks", that lists the checks', async () => {
    const context = await browser.newContext({ timezoneId: 'UTC' });
    const page = await context.newPage();
    const keys = ['VideoQc.test_frame_count @ video', 'VideoQc.test_is_start_bounded @ video', 'VideoQc.test_match_expected_fps @ video'];
    await patchResults(page, results => {
      for (const key of keys) {
        const test = key.split(' @ ')[0].split('.')[1];
        results.results.push({
          group: 'Video', suite: 'example.qc.VideoQc', test, stream: null, status: 'error', message: 'No video file found.',
          description: `About ${test}.`, metrics: {}, metric_specs: {}, tables: {}, artifacts: [], data: null,
          error: { type: 'FileNotFoundError', message: 'No video file found.', traceback: 'Traceback' }, key,
        });
      }
    });
    const { appUrl } = await import('../helpers.mjs');
    await page.goto(appUrl() + sessionUrl(SESSION));
    await page.waitForSelector('.group[data-group="Video"] .result.block', { timeout: 90000 });
    const block = page.locator('.group[data-group="Video"] > .result.block');
    assert.equal(await block.count(), 1);
    assert.equal(await block.locator('> summary .test').textContent(), '3 checks');
    assert.equal(await block.locator('> summary .msg-line').textContent(), 'No video file found.');
    // the message once: the checks inside show no message line of their own
    assert.equal(await block.locator('.checks .msg-line').count(), 0);

    await block.locator('> summary').click();
    const checks = block.locator('.checks > details.result');
    assert.deepEqual(await checks.locator('> summary .test').allTextContents(), ['Frame count', 'Is start bounded', 'Match expected FPS']);
    // each check still opens to its own evidence and footer
    const fps = block.locator(`.checks > details.result[data-key="${keys[2]}"]`);
    assert.equal(await fps.evaluate(e => e.open), false);
    await fps.locator('> summary').click();
    assert.match(await fps.locator('.error-info').innerText(), /FileNotFoundError/);
    assert.equal(await fps.locator('.foot .key').textContent(), keys[2]);
    await context.close();
  });

  it('a ?key= inside a block of checks opens the block and highlights the check', async () => {
    const context = await browser.newContext({ timezoneId: 'UTC' });
    const page = await context.newPage();
    const keys = ['VideoQc.test_a @ video', 'VideoQc.test_b @ video'];
    await patchResults(page, results => {
      for (const key of keys) {
        results.results.push({ group: 'Video', suite: 'example.qc.VideoQc', test: key.split(' @ ')[0].split('.')[1], stream: null,
          status: 'failed', message: 'Same.', description: null, metrics: {}, metric_specs: {}, tables: {}, artifacts: [], data: null, error: null, key });
      }
    });
    const { appUrl } = await import('../helpers.mjs');
    await page.goto(appUrl() + sessionUrl(SESSION, `key=${encodeURIComponent(keys[1])}&`));
    const hl = page.locator('.result.block .result.hl');
    await hl.waitFor({ timeout: 90000 });
    assert.equal(await hl.getAttribute('data-key'), keys[1]);
    assert.equal(await page.locator('.result.block').evaluate(e => e.open), true);
    assert.equal(await hl.evaluate(e => e.open), true);
    await context.close();
  });

  it('an unknown session says it is not in the cache', async () => {
    const { page, context } = await openApp(browser, sessionUrl('nope'), { wait: SESSION_READY });
    assert.match(await page.innerText('.session-page .msg.error'), /not in the QC cache/);
    await context.close();
  });
});

describe('test page', () => {
  let browser;
  before(async () => { browser = await launch(); });
  after(async () => { await browser.close(); });

  it('loads and renders artifacts for a check on demand', async () => {
    const { page, context } = await openApp(browser, testUrl(PLOT), { wait: TEST_READY });
    const session = page.locator('.test-artifact-session').filter({ hasText: SESSION });
    assert.equal(await session.locator('img').count(), 0);
    await session.getByRole('button', { name: 'Show artifacts' }).click();
    const image = session.locator('img');
    await image.scrollIntoViewIfNeeded();
    await page.waitForFunction(img => img.complete && img.naturalWidth > 0, await image.elementHandle());
    assert.match(await image.getAttribute('src'), /Behavior\.test_event_plot\.asset\.png$/);
    await context.close();
  });

  it('draws one chart per metric with one circle per session', async () => {
    const { page, context, problems } = await openApp(browser, testUrl(RATE), { wait: TEST_READY });
    assert.equal(await page.textContent('h1'), 'Event rate');
    assert.equal(await page.textContent('.test-key'), RATE);
    assert.deepEqual(await page.$$eval('.metrics-panel .chart', els => els.map(e => e.dataset.metric)), ['n_events', 'rate_hz']);
    // and the same metrics per rig
    assert.deepEqual(await page.$$eval('.spread-panel .spread', els => els.map(e => e.dataset.metric)), ['n_events', 'rate_hz']);
    assert.equal((await page.$$('.chart[data-metric="rate_hz"] svg circle.pt')).length, 3);
    assert.ok(await page.$('.chart[data-metric="rate_hz"] svg rect.band'));
    assert.equal((await page.$$('.chart[data-metric="n_events"] svg rect.band')).length, 0);
    assert.ok((await page.$$('.chart[data-metric="rate_hz"] svg .ytick')).length >= 3);
    assert.deepEqual(problems, []);
    await context.close();
  });

  it('keeps to the sessions of the matrix filters', async () => {
    const { page, context } = await openApp(browser, testUrl(RATE, 'rig=rig-a&'), { wait: TEST_READY });
    assert.equal((await page.$$('.chart[data-metric="rate_hz"] svg .pt')).length, 2);
    assert.match(await page.getAttribute('.crumb a', 'href'), /rig=rig-a/);
    await context.close();
  });

  it('plots each instance with its own marker', async () => {
    const { page, context } = await openApp(browser, testUrl(CAMERA), { wait: TEST_READY });
    const chart = '.chart[data-metric="frame_rate_hz"]';
    assert.equal((await page.$$(`${chart} svg .pt`)).length, 6);
    assert.deepEqual(new Set(await page.$$eval(`${chart} svg .pt`, els => els.map(e => e.tagName))), new Set(['circle', 'rect']));
    assert.deepEqual(await page.$$eval(`${chart} .legend .inst`, els => els.map(e => e.textContent.trim())), ['FaceCamera', 'SideCamera']);
    await context.close();
  });

  it('lists the failing sessions, linking to the session page at the result', async () => {
    const { page, context } = await openApp(browser, testUrl(REGISTER), { wait: TEST_READY });
    const rows = await page.$$eval('table.failing tbody tr', trs => trs.map(r => [...r.cells].map(c => c.textContent.trim())));
    assert.deepEqual(rows.map(r => r.slice(0, 3)), [['2026-01-07', 'rig-b', '✕ failed'], ['2026-01-05', 'rig-a', '✕ failed']]);
    assert.match(rows[0][3], /Some requests got no response\./);
    const href = await page.getAttribute('table.failing tbody tr a', 'href');
    assert.equal(href, `session/rig-b_100001_2026-01-07?key=${encodeURIComponent(REGISTER)}&${ROOT}`);
    await page.click('table.failing tbody tr a');
    await page.waitForSelector('.result.hl', { timeout: 90000 });
    await context.close();
  });

  it('the matrix links carry its filters to the test and session pages', async () => {
    const { page, context } = await openApp(browser, `?${ROOT}&rig=rig-a`);
    const key = await page.getAttribute(`tr.check[data-key="${REGISTER}"] a.key`, 'href');
    assert.equal(key, `test?key=${encodeURIComponent(REGISTER)}&${ROOT}&rig=rig-a`);
    await context.close();
  });
});
