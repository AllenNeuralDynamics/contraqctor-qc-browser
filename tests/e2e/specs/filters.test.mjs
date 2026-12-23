import { describe, it, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { launch, openApp, appUrl, columns, waitForColumns, FIXTURES } from '../helpers.mjs';

const ROOT = `?root=${FIXTURES}&range=all`;
const MANY = '?root=fixtures/many/&range=all';
const LEGACY = '?root=fixtures/legacy/&range=all';
const BOX = '#session-search';

const chips = page => page.$$eval('.chips .chip-label', els => els.map(e => e.textContent));
const options = page => page.$$eval('#search-list [role=option] .v', els => els.map(e => e.textContent));
const groups = page => page.$$eval('#search-list .suggest-head', els => els.map(e => e.textContent));

describe('session search', () => {
  let browser;
  before(async () => { browser = await launch(); });
  after(async () => { await browser.close(); });

  it('picks a rig from the autocomplete, grouped by field with session counts', async () => {
    const { page, context, problems } = await openApp(browser, ROOT);
    assert.equal(await page.getAttribute(BOX, 'role'), 'combobox');
    assert.equal(await page.getAttribute(BOX, 'aria-expanded'), 'false');
    await page.fill(BOX, 'rig-a');
    await page.waitForSelector('#search-list[role=listbox]');
    assert.equal(await page.getAttribute(BOX, 'aria-expanded'), 'true');
    assert.deepEqual(await groups(page), ['Rig', 'Session']);
    const rig = page.locator('.suggest-opt[data-field="rig"]');
    assert.equal(await rig.count(), 1);
    assert.equal(await rig.locator('.n').textContent(), '2');
    await rig.click();
    await waitForColumns(page, 2);
    assert.deepEqual(await columns(page), ['01-06 100002', '01-05 100001']);
    assert.deepEqual(await chips(page), ['rig: rig-a']);
    assert.equal(await page.inputValue(BOX), '');
    assert.match(page.url(), /[?&]rig=rig-a(&|$)/);
    assert.deepEqual(problems, []);
    await context.close();
  });

  it('exp: narrows to experimenters; arrows, Enter, Esc and Backspace work from the keyboard', async () => {
    const { page, context } = await openApp(browser, ROOT);
    await page.fill(BOX, 'exp:ada');
    await page.waitForSelector('#search-list');
    assert.deepEqual(await groups(page), ['Experimenter']);
    assert.deepEqual(await options(page), ['Ada Example']);
    assert.equal(await page.getAttribute(BOX, 'aria-activedescendant'), null);
    await page.press(BOX, 'ArrowDown');
    await page.waitForFunction(sel => document.querySelector(sel).getAttribute('aria-activedescendant') === 'search-opt-0', BOX);
    assert.equal(await page.getAttribute('#search-opt-0', 'aria-selected'), 'true');
    await page.press(BOX, 'Enter');
    await waitForColumns(page, 2);
    assert.deepEqual(await columns(page), ['01-07 100001', '01-05 100001']);
    assert.deepEqual(await chips(page), ['experimenter: Ada Example']);
    assert.match(page.url(), /[?&]experimenter=Ada%20Example(&|$)/);

    // a second field is AND'd: rig-a and Ada
    await page.fill(BOX, 'rig:');
    await page.waitForSelector('#search-list');
    assert.deepEqual(await options(page), ['rig-a', 'rig-b']);
    await page.press(BOX, 'Escape');
    await page.waitForSelector('#search-list', { state: 'detached' });
    await page.fill(BOX, 'rig:rig-a');
    await page.press(BOX, 'ArrowDown');
    await page.press(BOX, 'Enter');
    await waitForColumns(page, 1);
    assert.deepEqual(await columns(page), ['01-05 100001']);

    // values of one field are OR'd
    await page.fill(BOX, 'rig:rig-b');
    await page.press(BOX, 'ArrowDown');
    await page.press(BOX, 'Enter');
    await waitForColumns(page, 2);
    assert.deepEqual(await chips(page), ['rig: rig-a', 'rig: rig-b', 'experimenter: Ada Example']);

    // Backspace in the empty box removes the last chip
    await page.press(BOX, 'Backspace');
    await waitForColumns(page, 3);
    assert.deepEqual(await chips(page), ['rig: rig-a', 'rig: rig-b']);
    await page.click('.chip:has-text("rig: rig-b") button');
    await waitForColumns(page, 2);
    await context.close();
  });

  it('a session id typed in full lands on that one column, with a link to the session', async () => {
    const { page, context } = await openApp(browser, ROOT);
    await page.fill(BOX, 'rig-a_100002_2026-01-06');
    await page.press(BOX, 'Escape');
    await page.press(BOX, 'Enter');
    await waitForColumns(page, 1);
    assert.deepEqual(await columns(page), ['01-06 100002']);
    assert.deepEqual(await chips(page), ['session: rig-a_100002_2026-01-06']);
    assert.match(page.url(), /[?&]session=rig-a_100002_2026-01-06(&|$)/);
    const open = page.locator('.chip a.chip-open');
    assert.match(await open.getAttribute('href'), /^session\/rig-a_100002_2026-01-06\?/);
    await open.click();
    await page.waitForSelector('.session-page h1:has-text("rig-a_100002_2026-01-06")', { timeout: 90000 });
    await context.close();
  });

  it('a session name matches exactly too; anything else adds nothing and says no match', async () => {
    const { page, context } = await openApp(browser, ROOT);
    await page.fill(BOX, 'rig-a_1000');
    await page.press(BOX, 'Escape');
    await page.press(BOX, 'Enter');
    assert.match(await page.textContent('#search-hint'), /no match/);
    assert.deepEqual(await chips(page), []);
    assert.equal((await columns(page)).length, 3);

    await page.fill(BOX, '100001_20260107T144500Z');
    await page.press(BOX, 'Escape');
    await page.press(BOX, 'Enter');
    await waitForColumns(page, 1);
    assert.deepEqual(await columns(page), ['01-07 100001']);
    await context.close();
  });

  it('scales to 36 rigs: at most 8 suggestions per field, prefix matches first', async () => {
    const { page, context, problems } = await openApp(browser, MANY);
    await waitForColumns(page, 42);
    await page.fill(BOX, 'rig');
    await page.waitForSelector('#search-list');
    assert.equal(await page.locator('.suggest-opt[data-field="rig"]').count(), 8);
    await page.fill(BOX, 'rig:rig-3');
    await page.waitForFunction(() => document.querySelectorAll('.suggest-opt').length === 7);
    assert.deepEqual(await options(page), ['rig-30', 'rig-31', 'rig-32', 'rig-33', 'rig-34', 'rig-35', 'rig-36']);
    await page.fill(BOX, 'rig:rig-01');
    assert.equal(await page.textContent('.suggest-opt .n'), '2');
    assert.deepEqual(problems, []);
    await context.close();
  });

  it('reads a cache where only some parts have the experimenter column', async () => {
    const { page, context } = await openApp(browser, MANY);
    await waitForColumns(page, 42);
    await page.fill(BOX, 'exp:');
    await page.waitForSelector('#search-list');
    assert.deepEqual(await options(page), ['Ada Example', 'Bo Sample', 'Cy Placeholder']);
    assert.equal(await page.textContent('.suggest-opt:has-text("Ada Example") .n'), '15');
    await page.click('.suggest-opt:has-text("Ada Example")');
    await waitForColumns(page, 15);
    await context.close();
  });

  it('shows unknown for the rig, subject and experimenter of a session without metadata', async () => {
    const { page, context } = await openApp(browser, MANY);
    await waitForColumns(page, 42);
    const last = page.locator('table.matrix thead th.col').last();
    assert.equal(await last.locator('.subj').textContent(), 'unknown');
    assert.match(await last.getAttribute('title'), /rig unknown, subject unknown, experimenter unknown/);
    await context.close();
  });

  it('reads a cache whose parts all predate the experimenter column', async () => {
    const { page, context, problems } = await openApp(browser, LEGACY);
    await waitForColumns(page, 3);
    await page.fill(BOX, 'exp:');
    assert.equal(await page.getAttribute(BOX, 'aria-expanded'), 'false');
    await page.fill(BOX, 'rig:rig-b');
    await page.press(BOX, 'ArrowDown');
    await page.press(BOX, 'Enter');
    await waitForColumns(page, 1);
    assert.match(await page.locator('table.matrix thead th.col').getAttribute('title'), /experimenter unknown/);
    assert.deepEqual(problems, []);
    await context.close();
  });
});

describe('date presets', () => {
  let browser;
  before(async () => { browser = await launch(); });
  after(async () => { await browser.close(); });

  // "today" is 2026-01-07 in the browser (UTC), the day of the newest fixture session
  async function openOn(route) {
    const context = await browser.newContext({ viewport: { width: 1366, height: 768 }, timezoneId: 'UTC' });
    await context.clock.setFixedTime(new Date('2026-01-07T20:00:00Z'));
    const page = await context.newPage();
    await page.goto(appUrl() + route);
    await page.waitForSelector('table.matrix, .empty:not(.loading)', { timeout: 90000 });
    return { page, context };
  }

  const pressed = page => page.$$eval('.presets .opt[aria-pressed="true"]', els => els.map(e => e.textContent));

  it('the last week is the default: an address without dates shows it and does not name it', async () => {
    const { page, context } = await openOn(`?root=${FIXTURES}`);
    assert.deepEqual(await pressed(page), ['Last week']);
    await waitForColumns(page, 3);
    assert.doesNotMatch(page.url(), /range=|from=|to=/);

    await page.click('.presets .opt[data-range="all"]');
    await page.waitForFunction(() => /[?&]range=all(&|$)/.test(location.search));
    assert.deepEqual(await pressed(page), ['All time']);

    await page.click('.presets .opt[data-range="7d"]');
    await page.waitForFunction(() => !/range=/.test(location.search));
    assert.deepEqual(await pressed(page), ['Last week']);
    await context.close();
  });

  it('preset buttons count back from today and are kept as presets in the address', async () => {
    const { page, context } = await openOn(ROOT);
    assert.deepEqual(await page.$$eval('.presets .opt[data-range]', els => els.map(e => e.textContent)),
      ['Today', 'Last 3 days', 'Last week', 'Last month', 'All time']);
    assert.deepEqual(await pressed(page), ['All time']);

    await page.click('.presets .opt[data-range="today"]');
    await waitForColumns(page, 1);
    assert.deepEqual(await columns(page), ['01-07 100001']);
    assert.match(page.url(), /[?&]range=today(&|$)/);
    assert.doesNotMatch(page.url(), /from=|to=/);
    assert.deepEqual(await pressed(page), ['Today']);

    await page.click('.presets .opt[data-range="3d"]');
    await waitForColumns(page, 3);
    assert.match(page.url(), /[?&]range=3d(&|$)/);

    await page.goto(appUrl() + `?root=${FIXTURES}&range=30d`);
    await page.waitForSelector('table.matrix', { timeout: 90000 });
    assert.deepEqual(await pressed(page), ['Last month']);
    await page.click('.presets .opt[data-range="all"]');
    await page.waitForFunction(() => /[?&]range=all(&|$)/.test(location.search));
    await context.close();
  });

  it('the custom range is hidden by default and shown for dates that are no preset', async () => {
    const { page, context } = await openOn(ROOT);
    assert.equal(await page.locator('.filters input.from').count(), 0);
    assert.equal(await page.getAttribute('.custom-toggle', 'aria-expanded'), 'false');
    await page.click('.custom-toggle');
    await page.waitForSelector('.filters input.from');
    assert.equal(await page.getAttribute('.custom-toggle', 'aria-expanded'), 'true');
    await context.close();

    const custom = await openOn(`${ROOT}&from=2026-01-06&to=2026-01-06`);
    assert.equal(await custom.page.inputValue('.filters input.from'), '2026-01-06');
    assert.deepEqual(await pressed(custom.page), []);
    await waitForColumns(custom.page, 1);
    await custom.context.close();

    // dates that are exactly a preset's show the preset, not the inputs
    const preset = await openOn(`${ROOT}&from=2026-01-07&to=2026-01-07`);
    assert.deepEqual(await pressed(preset.page), ['Today']);
    assert.equal(await preset.page.locator('.filters input.from').count(), 0);
    await preset.context.close();
  });

  it('opening the custom range while a preset is pressed fills in the preset\'s days', async () => {
    const { page, context } = await openOn(`${ROOT}&range=3d`);
    await page.click('.custom-toggle');
    await page.waitForSelector('.filters input.from');
    await page.waitForFunction(() => /from=2026-01-05/.test(location.search) && /to=2026-01-07/.test(location.search));
    assert.equal(await page.inputValue('.filters input.from'), '2026-01-05');
    assert.equal(await page.inputValue('.filters input.to'), '2026-01-07');
    assert.doesNotMatch(page.url(), /range=/);
    await waitForColumns(page, 3);
    await context.close();
  });

  it('the arrow keys move through the suggestions without moving the caret, scrolling the active one into view', async () => {
    const { page, context } = await openOn(MANY);
    await page.fill(BOX, 'rig');
    await page.waitForSelector('#search-list');
    await page.evaluate(sel => document.querySelector(sel).setSelectionRange(1, 1), BOX);
    await page.press(BOX, 'ArrowDown');
    await page.press(BOX, 'ArrowDown');
    await page.waitForFunction(sel => document.querySelector(sel).getAttribute('aria-activedescendant') === 'search-opt-1', BOX);
    assert.equal(await page.evaluate(sel => document.querySelector(sel).selectionStart, BOX), 1);
    await page.press(BOX, 'ArrowUp');
    await page.press(BOX, 'ArrowUp');
    const last = await page.$$eval('#search-list [role=option]', els => els.length - 1);
    await page.waitForFunction(([sel, id]) => document.querySelector(sel).getAttribute('aria-activedescendant') === id, [BOX, `search-opt-${last}`]);
    assert.equal(await page.evaluate(sel => document.querySelector(sel).selectionStart, BOX), 1);
    const visible = await page.evaluate(id => {
      const list = document.getElementById('search-list').getBoundingClientRect();
      const option = document.getElementById(id).getBoundingClientRect();
      return option.top >= list.top - 1 && option.bottom <= list.bottom + 1;
    }, `search-opt-${last}`);
    assert.ok(visible);
    await context.close();
  });
});
