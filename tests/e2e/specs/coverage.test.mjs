import { it } from 'node:test';
import assert from 'node:assert/strict';
import { appUrl, FIXTURES, launch } from '../helpers.mjs';

it('shows a shared session in one row and opens QC from the selected pipeline', async () => {
  const browser = await launch();
  try {
    const page = await browser.newPage();
    await page.route('**/pipelines.json', route => route.fulfill({ json: [
      { id: 'AindVrForaging', name: 'VR Foraging', root: FIXTURES },
      { id: 'AindPhysioFip', name: 'FIP', root: 'fip/' },
      { id: 'AindDynamicForaging', name: 'Dynamic Foraging', root: 'unavailable/' },
    ] }));
    await page.route('**/unavailable/cache/manifest.json', route => route.fulfill({ status: 503 }));
    await page.route('**/fip/**', async route => {
      const path = new URL(route.request().url()).pathname.replace('/fip/', '/' + FIXTURES);
      await route.fulfill({ response: await route.fetch({ url: new URL(path, appUrl()).href }) });
    });
    await page.goto(appUrl() + 'coverage?root=' + FIXTURES);
    const row = page.getByRole('row').filter({ hasText: 'rig-a_100002_2026-01-06' });
    await row.waitFor();
    assert.equal(await page.locator('.coverage-table tbody tr').count(), 3);
    assert.equal(await row.getByRole('link').count(), 2);
    assert.match(await row.innerText(), /Unavailable/);
    await page.getByRole('searchbox').fill('100002');
    assert.equal(await page.locator('.coverage-table tbody tr').count(), 1);
    await row.getByRole('link', { name: /Open FIP QC/ }).click();
    await page.locator('.session-page h1').waitFor();
    assert.equal(new URL(page.url()).searchParams.get('root'), new URL('fip/', appUrl()).href);
  } finally {
    await browser.close();
  }
});
