import { chromium } from 'playwright-core';
import { existsSync, readdirSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';

/** Finds a Chromium: CHROME_PATH, else one installed by `npx playwright-core install chromium`. */
export function findChrome() {
  if (process.env.CHROME_PATH) return process.env.CHROME_PATH;
  const roots = [
    path.join(os.homedir(), 'AppData/Local/ms-playwright'),
    path.join(os.homedir(), '.cache/ms-playwright'),
    path.join(os.homedir(), 'Library/Caches/ms-playwright'),
  ];
  const binaries = ['chrome-win64/chrome.exe', 'chrome-win/chrome.exe', 'chrome-linux64/chrome', 'chrome-linux/chrome', 'chrome-mac/Chromium.app/Contents/MacOS/Chromium'];
  for (const root of roots.filter(existsSync)) {
    const dirs = readdirSync(root).filter(d => /^chromium-\d+$/.test(d)).sort().reverse();
    for (const dir of dirs) for (const bin of binaries) {
      const candidate = path.join(root, dir, bin);
      if (existsSync(candidate)) return candidate;
    }
  }
  throw new Error('No Chromium found. Run `npx playwright-core install chromium` or set CHROME_PATH.');
}

export const appUrl = () => {
  if (!process.env.BASE_URL) throw new Error('BASE_URL is not set: run the suite with `npm test` (it starts the app).');
  return process.env.BASE_URL.replace(/\/$/, '') + '/';
};

export const launch = () => chromium.launch({ executablePath: findChrome(), headless: true });

/** The fixture data root (3 synthetic sessions on 2 rigs, and their cache), as a ?root= value. */
export const FIXTURES = 'fixtures/results/';

/**
 * Opens the app at `route` (for example `?root=fixtures/`) in a fresh context, in UTC, and waits for the matrix or
 * an empty/error state. Console errors and page errors are collected in `problems`.
 */
export async function openApp(browser, route, { viewport = { width: 1366, height: 768 }, wait = 'table.matrix, .empty:not(.loading), .msg.error' } = {}) {
  const context = await browser.newContext({ viewport, timezoneId: 'UTC' });
  const page = await context.newPage();
  const problems = [];
  page.on('console', m => { if (m.type() === 'error' && !/favicon|Failed to load resource/.test(m.text())) problems.push(m.text().slice(0, 300)); });
  page.on('pageerror', e => problems.push('pageerror: ' + e.message));
  await page.goto(appUrl() + route);
  if (wait) await page.waitForSelector(wait, { timeout: 90000 });
  return { page, context, problems };
}

/** Header text of each session column, left to right: "rig date". */
export const columns = page =>
  page.$$eval('table.matrix thead th.col', els => els.map(e => e.innerText.replace(/\s+/g, ' ').trim()));

/** The shown check rows: key (short), with "/instance" for instance rows. */
export const rows = page =>
  page.$$eval('table.matrix tbody tr.check', els => els.map(e =>
    e.dataset.instance ? `${e.dataset.key}/${e.dataset.instance}` : e.dataset.key));

/** Waits until the matrix has `n` session columns. */
export const waitForColumns = (page, n, timeout = 30000) =>
  page.waitForFunction(count => document.querySelectorAll('table.matrix thead th.col').length === count, n, { timeout });
