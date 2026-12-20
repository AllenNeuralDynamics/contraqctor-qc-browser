// Vendors DuckDB-WASM (the engine that reads the QC Parquet cache) into the app's static files.
//
//   node scripts/vendor-duckdb.mjs
//
// It installs @duckdb/duckdb-wasm into tools/duckdb, bundles its browser entry with esbuild (it imports apache-arrow by
// bare name, which a browser cannot resolve), and copies the "exception handling" wasm build and its worker next to it.
// The output (~37 MB, mostly wasm) is not committed: run this before `dotnet publish`. Without it the app still works;
// pages that read the cache say the engine is missing.
import { spawnSync } from 'node:child_process';
import { copyFileSync, existsSync, mkdirSync, readdirSync, rmSync, statSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const tool = path.join(root, 'tools', 'duckdb');
const out = path.join(root, 'src', 'Qc.App', 'wwwroot', 'lib', 'duckdb');

const npm = process.platform === 'win32' ? 'npm.cmd' : 'npm';
const install = spawnSync(npm, ['install', '--no-audit', '--no-fund', '--loglevel=error'], { cwd: tool, stdio: 'inherit', shell: process.platform === 'win32' });
if (install.status !== 0) {
  console.error('npm install failed in tools/duckdb');
  process.exit(install.status ?? 1);
}

const { build } = await import(pathToFileURL(path.join(tool, 'node_modules', 'esbuild', 'lib', 'main.js')).href);
const dist = path.join(tool, 'node_modules', '@duckdb', 'duckdb-wasm', 'dist');
for (const f of ['duckdb-browser.mjs', 'duckdb-eh.wasm', 'duckdb-browser-eh.worker.js'])
  if (!existsSync(path.join(dist, f))) throw new Error(`@duckdb/duckdb-wasm has no dist/${f}: is the version right?`);

rmSync(out, { recursive: true, force: true });
mkdirSync(out, { recursive: true });

await build({
  entryPoints: { duckdb: path.join(dist, 'duckdb-browser.mjs') },
  outdir: out,
  bundle: true,
  format: 'esm',
  platform: 'browser',
  target: 'es2022',
  minify: true,
  legalComments: 'none',
  logLevel: 'warning',
});
for (const f of ['duckdb-eh.wasm', 'duckdb-browser-eh.worker.js']) copyFileSync(path.join(dist, f), path.join(out, f));

const size = readdirSync(out).reduce((n, f) => n + statSync(path.join(out, f)).size, 0);
console.log(`DuckDB-WASM vendored to ${path.relative(root, out)} (${(size / 1024 / 1024).toFixed(1)} MB)`);
