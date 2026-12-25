import { describe, it, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, mkdirSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { launch, appUrl, FIXTURES } from '../helpers.mjs';

const ROOT = `root=${encodeURIComponent(FIXTURES)}&range=all`;
const SESSION = 'rig-a_100002_2026-01-06';
const PLOT = 'EventsQc.test_event_plot @ events';
const RATE = 'EventsQc.test_event_rate @ events';
const PNG = readFileSync(path.resolve(path.dirname(fileURLToPath(import.meta.url)),
  `../../fixtures/results/${SESSION}/assets/Behavior.test_event_plot.asset.png`));
const SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="20"><rect width="40" height="20" fill="#4d725c"/></svg>';
const CARD = `.result[data-key="${PLOT}"]`;
const DIALOG = 'dialog.lightbox';

/** With E2E_SHOTS=<folder>, saves a screenshot of the page there. */
async function shot(page, name) {
  if (!process.env.E2E_SHOTS) return;
  mkdirSync(process.env.E2E_SHOTS, { recursive: true });
  await page.screenshot({ path: path.join(process.env.E2E_SHOTS, `lightbox-${name}.png`) });
}

/** The session page with three images on the plot check (the fixture's PNG, another PNG and an SVG) and one on another check. */
async function openSession(browser, options = {}) {
  const context = await browser.newContext({ timezoneId: 'UTC', viewport: { width: 1280, height: 800 }, ...options });
  const page = await context.newPage();
  const problems = [];
  page.on('pageerror', e => problems.push(e.message));
  await page.route(`**/fixtures/results/${SESSION}/results.json`, async route => {
    const response = await route.fetch();
    const results = await response.json();
    const plot = results.results.find(r => r.key === PLOT);
    plot.artifacts.push(
      { name: 'second', codec: 'png', media_type: 'image/png', path: 'assets/second.png' },
      { name: 'vector', codec: 'svg', media_type: 'image/svg+xml', path: 'assets/pic.svg' });
    results.results.find(r => r.key === RATE).artifacts = [{ name: 'elsewhere', codec: 'png', media_type: 'image/png', path: 'assets/elsewhere.png' }];
    await route.fulfill({ response, body: JSON.stringify(results) });
  });
  await page.route(`**/${SESSION}/assets/second.png`, r => r.fulfill({ status: 200, contentType: 'image/png', body: PNG }));
  await page.route(`**/${SESSION}/assets/elsewhere.png`, r => r.fulfill({ status: 200, contentType: 'image/png', body: PNG }));
  await page.route(`**/${SESSION}/assets/pic.svg`, r => r.fulfill({ status: 200, contentType: 'image/svg+xml', body: SVG }));
  await page.goto(appUrl() + `session/${SESSION}?key=${encodeURIComponent(PLOT)}&passed=show&${ROOT}`);
  await page.waitForSelector(`${CARD} .artifact[data-name="vector"] img`, { timeout: 90000 });
  return { context, page, problems };
}

const caption = page => page.textContent(`${DIALOG} .lb-name`);
const shown = page => page.$eval(`${DIALOG} .lb-stage img`, img => img.getAttribute('src'));
const focused = page => page.evaluate(() => {
  const e = document.activeElement;
  return e.closest('.artifact')?.dataset.name ?? e.className;
});

describe('image lightbox', () => {
  let browser;
  before(async () => { browser = await launch(); });
  after(async () => { await browser.close(); });

  it('opens a clicked image over the page, steps through the images of its check, and closes', async () => {
    const { context, page, problems } = await openSession(browser);
    const opener = page.locator(`${CARD} .artifact[data-name="asset"] .a-zoom`);
    await opener.click();
    await page.waitForSelector(`${DIALOG}[open]`);
    assert.equal(await page.$eval(DIALOG, d => d.matches(':modal')), true);
    assert.equal(await caption(page), 'asset');
    assert.match(await shown(page), /assets\/Behavior\.test_event_plot\.asset\.png$/);
    assert.equal(await page.textContent(`${DIALOG} .lb-count`), '1 / 3');
    assert.match(await page.textContent(`${DIALOG} .lb-check`), /\S/);
    // the original stays one click away
    assert.match(await page.getAttribute(`${DIALOG} .lb-open`, 'href'), /assets\/Behavior\.test_event_plot\.asset\.png$/);
    assert.equal(await page.getAttribute(`${DIALOG} .lb-open`, 'target'), '_blank');
    // the image is scaled to fit the viewport: as large as the stage allows, one side filling it
    await page.waitForFunction(() => document.querySelector('dialog.lightbox .lb-stage img').complete);
    // measure once the opening animation, which scales the image up, is done
    await page.$eval(DIALOG, d => Promise.all(d.getAnimations({ subtree: true }).map(a => a.finished)));
    const box = await page.locator(`${DIALOG} .lb-stage img`).boundingBox();
    const stage = await page.$eval(`${DIALOG} .lb-stage`, e => {
      const s = getComputedStyle(e);
      return { w: e.clientWidth - parseFloat(s.paddingLeft) - parseFloat(s.paddingRight), h: e.clientHeight - parseFloat(s.paddingTop) - parseFloat(s.paddingBottom) };
    });
    assert.ok(box.width <= stage.w + 1 && box.height <= stage.h + 1, JSON.stringify({ box, stage }));
    assert.ok(box.width >= stage.w - 4 || box.height >= stage.h - 4, JSON.stringify({ box, stage }));
    await shot(page, 'open');

    // arrows step through the check's images only, round and round
    await page.keyboard.press('ArrowRight');
    assert.equal(await caption(page), 'second');
    assert.equal(await page.textContent(`${DIALOG} .lb-count`), '2 / 3');
    await page.keyboard.press('ArrowRight');
    assert.equal(await caption(page), 'vector');
    // an SVG has no link to its file
    assert.equal(await page.isVisible(`${DIALOG} .lb-open`), false);
    await page.keyboard.press('ArrowRight');
    assert.equal(await caption(page), 'asset');
    await page.keyboard.press('ArrowLeft');
    assert.equal(await caption(page), 'vector');
    await page.click(`${DIALOG} .lb-next`);
    assert.equal(await caption(page), 'asset');
    await page.click(`${DIALOG} .lb-prev`);
    assert.equal(await caption(page), 'vector');

    // Esc closes, and focus is back on the image that opened it
    await page.keyboard.press('Escape');
    await page.waitForSelector(`${DIALOG}:not([open])`, { state: 'attached' });
    assert.equal(await focused(page), 'asset');

    // the close button, and a click on the backdrop, close it too
    await page.locator(`${CARD} .artifact[data-name="second"] .a-zoom`).click();
    await page.waitForSelector(`${DIALOG}[open]`);
    assert.equal(await caption(page), 'second');
    await page.click(`${DIALOG} .lb-close`);
    await page.waitForSelector(`${DIALOG}:not([open])`, { state: 'attached' });
    assert.equal(await focused(page), 'second');
    await opener.click();
    await page.waitForSelector(`${DIALOG}[open]`);
    // the stage's margin below the image, off the step buttons
    await page.mouse.click(640, 792);
    await page.waitForSelector(`${DIALOG}:not([open])`, { state: 'attached' });

    // an image of another check is on its own: no steps
    const other = `.result[data-key="${RATE}"]`;
    if (!(await page.$eval(other, d => d.open))) await page.click(`${other} > summary`);
    await page.locator(`${other} .a-zoom`).click();
    await page.waitForSelector(`${DIALOG}[open]`);
    assert.equal(await caption(page), 'elsewhere');
    assert.equal(await page.isVisible(`${DIALOG} .lb-next`), false);
    assert.equal(await page.textContent(`${DIALOG} .lb-count`), '');
    await page.keyboard.press('Escape');
    assert.deepEqual(problems, []);
    await context.close();
  });

  it('keeps focus inside the dialog and opens from the keyboard', async () => {
    const { context, page } = await openSession(browser);
    await page.focus(`${CARD} .artifact[data-name="vector"] .a-zoom`);
    await page.keyboard.press('Enter');
    await page.waitForSelector(`${DIALOG}[open]`);
    assert.equal(await caption(page), 'vector');
    for (let i = 0; i < 8; i++) {
      await page.keyboard.press('Tab');
      assert.equal(await page.evaluate(() => !!document.activeElement.closest('dialog.lightbox') || document.activeElement === document.body), true);
    }
    await page.keyboard.press('Escape');
    await page.waitForSelector(`${DIALOG}:not([open])`, { state: 'attached' });
    assert.equal(await focused(page), 'vector');
    await context.close();
  });

  it('a modified click on a linked image still opens the file in a new tab', async () => {
    const { context, page } = await openSession(browser);
    const [popup] = await Promise.all([
      context.waitForEvent('page'),
      page.locator(`${CARD} .artifact[data-name="asset"] .a-zoom`).click({ modifiers: ['Control'] }),
    ]);
    assert.match(popup.url(), /assets\/Behavior\.test_event_plot\.asset\.png$/);
    assert.equal(await page.$eval(DIALOG, d => d.open).catch(() => false), false);
    await context.close();
  });

  it('does not animate when reduced motion is asked for', async () => {
    const { context, page } = await openSession(browser, { reducedMotion: 'reduce' });
    await page.locator(`${CARD} .artifact[data-name="asset"] .a-zoom`).click();
    await page.waitForSelector(`${DIALOG}[open]`);
    assert.equal(await page.$eval(`${DIALOG} .lb-stage img`, img => getComputedStyle(img).animationName), 'none');
    await page.setViewportSize({ width: 390, height: 760 });
    await shot(page, 'narrow');
    await context.close();
  });
});
