import { describe, it, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { launch, openApp, appUrl, FIXTURES } from '../helpers.mjs';

const ROOT = `root=${encodeURIComponent(FIXTURES)}&range=all`;

describe('app shell: name, boot screen, status glyphs', () => {
  let browser;
  before(async () => { browser = await launch(); });
  after(async () => { await browser.close(); });

  it('is called contraqctor viewer in the header and in every page title', async () => {
    const { page, context, problems } = await openApp(browser, `?${ROOT}`);
    assert.equal(await page.textContent('header.top .wordmark'), 'contraqctor viewer/');
    assert.equal(await page.title(), 'contraqctor viewer/matrix');
    await page.goto(appUrl() + `session/rig-a_100002_2026-01-06?${ROOT}`);
    await page.waitForSelector('.session-page .result', { timeout: 90000 });
    assert.equal(await page.title(), 'contraqctor viewer/rig-a_100002_2026-01-06');
    await page.goto(appUrl() + `compare?${ROOT}`);
    await page.waitForSelector('.compare-page .compare-pick input', { timeout: 90000 });
    assert.equal(await page.title(), 'contraqctor viewer/compare');
    assert.deepEqual(problems, []);
    await context.close();
  });

  it('shows the boot screen while the runtime loads, and removes it once the app renders', async () => {
    const context = await browser.newContext({ timezoneId: 'UTC' });
    const page = await context.newPage();
    // hold Blazor's script until the boot screen has been looked at
    let release;
    const held = new Promise(resolve => { release = resolve; });
    await page.route('**/_framework/blazor.webassembly*.js', async route => { await held; await route.continue(); });
    await page.goto(appUrl() + `?${ROOT}`, { waitUntil: 'commit' });
    const boot = page.locator('#app .boot');
    await boot.waitFor();
    assert.equal(await boot.getAttribute('role'), 'status');
    assert.equal(await boot.getAttribute('aria-label'), 'Loading contraqctor viewer');
    assert.equal(await page.textContent('.boot-mark'), 'contraqctor viewer/');
    assert.equal(await page.title(), 'contraqctor viewer');
    release();
    await page.waitForSelector('table.matrix', { timeout: 90000 });
    assert.equal(await page.locator('.boot').count(), 0);
    // the error bar is there, hidden until something goes wrong
    assert.equal(await page.locator('#blazor-error-ui').isVisible(), false);
    assert.match(await page.textContent('#blazor-error-ui'), /Something went wrong in contraqctor viewer\./);
    await context.close();
  });

  it('replaces the boot screen with a message and a Reload link when the runtime cannot load', async () => {
    const context = await browser.newContext({ timezoneId: 'UTC' });
    const page = await context.newPage();
    await page.route('**/_framework/dotnet.native*.wasm', route => route.abort());
    await page.goto(appUrl() + `?${ROOT}`, { waitUntil: 'commit' });
    await page.waitForSelector('#app .boot.failed', { timeout: 90000 });
    assert.equal(await page.getAttribute('#app .boot', 'role'), 'alert');
    assert.match(await page.innerText('.boot-error'), /could not load/);
    assert.equal(await page.locator('.boot-bar').count(), 0);
    assert.equal(await page.getAttribute('.boot-reload', 'href'), '.');
    await context.close();
  });

  it('keeps the boot bar still with reduced motion', async () => {
    const context = await browser.newContext({ timezoneId: 'UTC', reducedMotion: 'reduce' });
    const page = await context.newPage();
    let release;
    const held = new Promise(resolve => { release = resolve; });
    await page.route('**/_framework/blazor.webassembly*.js', async route => { await held; await route.continue(); });
    await page.goto(appUrl() + `?${ROOT}`, { waitUntil: 'commit' });
    await page.locator('.boot-bar > span').waitFor({ state: 'attached' });
    assert.equal(await page.$eval('.boot-bar > span', e => getComputedStyle(e).animationName), 'none');
    release();
    await context.close();
  });

  it('marks each result with its status glyph on the session page', async () => {
    const { page, context } = await openApp(browser, `session/rig-a_100002_2026-01-06?passed=show&${ROOT}`, { wait: '.session-page .result' });
    const marks = await page.$$eval('.result > summary .mark', els => els.map(e => [[...e.classList].find(c => c.startsWith('s-')), e.textContent]));
    const glyph = { 's-failed': '✕', 's-error': '‼', 's-warning': '!', 's-passed': '✓', 's-skipped': '•' };
    assert.ok(marks.some(([s]) => s === 's-passed'));
    for (const [status, text] of marks) assert.equal(text, glyph[status], `${status} as ${text}`);
    await context.close();
  });
});
