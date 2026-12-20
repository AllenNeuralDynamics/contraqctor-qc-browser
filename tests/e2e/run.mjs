// Publishes the app, serves it with the fixtures mounted at /fixtures/, runs every spec against it (spec files in
// parallel; E2E_CONCURRENCY=1 for serial), and stops the server again.
//   npm test                          all specs
//   npm test -- specs/matrix.test.mjs one spec
// E2E_NO_PUBLISH=1 serves the existing publish/ output instead of publishing first (CI publishes in its own step).
// BASE_URL=http://... tests an already-running instance instead; it must serve tests/fixtures at /fixtures/.
import { spawn, spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const repo = path.resolve(here, '../..');
const site = path.join(repo, 'publish', 'wwwroot');

const freePort = () => new Promise(resolve => {
  const server = net.createServer().listen(0, '127.0.0.1', () => {
    const { port } = server.address();
    server.close(() => resolve(port));
  });
});

async function waitFor(url, ms = 30000) {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    try { if ((await fetch(url)).ok) return; } catch { /* not up yet */ }
    await new Promise(r => setTimeout(r, 200));
  }
  throw new Error('the site did not start: ' + url);
}

let server;
let baseUrl = process.env.BASE_URL;
if (!baseUrl) {
  if (!process.env.E2E_NO_PUBLISH) {
    const publish = spawnSync('dotnet', ['publish', path.join(repo, 'src/Qc.App'), '-c', 'Release', '-o', path.join(repo, 'publish')], { stdio: 'inherit' });
    if (publish.status !== 0) process.exit(publish.status ?? 1);
  }
  if (!existsSync(path.join(site, 'index.html'))) {
    console.error(`no published app at ${site}: run dotnet publish src/Qc.App -c Release -o publish`);
    process.exit(1);
  }
  const port = await freePort();
  baseUrl = `http://127.0.0.1:${port}`;
  server = spawn(process.execPath, [path.join(repo, 'scripts/serve-published.mjs'), site, String(port), '--mount', `fixtures=${path.join(repo, 'tests/fixtures')}`], { stdio: 'ignore' });
  await waitFor(baseUrl + '/fixtures/results/cache/manifest.json');
}

const files = process.argv.slice(2).length ? process.argv.slice(2) : ['specs/*.test.mjs'];
const result = spawnSync(process.execPath, ['--test', `--test-concurrency=${process.env.E2E_CONCURRENCY ?? Math.max(1, Math.min(4, Math.floor(os.cpus().length / 2)))}`, '--test-timeout=240000', ...files], {
  cwd: here, stdio: 'inherit', env: { ...process.env, BASE_URL: baseUrl },
});

server?.kill();
process.exit(result.status ?? 1);
