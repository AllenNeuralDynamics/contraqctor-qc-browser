// Vendors Monty (pydantic's Python sandbox, for the chat's run_python tool) into the app's static files. Adapted from
// catalog-browser.
//
//   node scripts/vendor-monty.mjs
//
// It installs @pydantic/monty into tools/monty, bundles its browser entry and worker with esbuild (the package imports
// @opentelemetry/api by bare name, which a browser cannot resolve), and copies the wasm core next to them. The output
// (~25 MB, mostly wasm) is not committed: run this before `dotnet publish`. Without it the app still works; the
// chat just doesn't offer run_python.
import { spawnSync } from 'node:child_process';
import { copyFileSync, existsSync, mkdirSync, readdirSync, rmSync, statSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const tool = path.join(root, 'tools', 'monty');
const out = path.join(root, 'src', 'Qc.App', 'wwwroot', 'lib', 'monty');

const npm = process.platform === 'win32' ? 'npm.cmd' : 'npm';
const install = spawnSync(npm, ['install', '--no-audit', '--no-fund', '--loglevel=error'], { cwd: tool, stdio: 'inherit', shell: process.platform === 'win32' });
if (install.status !== 0) {
  console.error('npm install failed in tools/monty');
  process.exit(install.status ?? 1);
}

const { build } = await import(pathToFileURL(path.join(tool, 'node_modules', 'esbuild', 'lib', 'main.js')).href);
const dist = path.join(tool, 'node_modules', '@pydantic', 'monty', 'dist', 'worker');
if (!existsSync(dist)) throw new Error('@pydantic/monty has no dist/worker: is the version right?');

rmSync(out, { recursive: true, force: true });
mkdirSync(path.join(out, 'component'), { recursive: true });

await build({
  entryPoints: { monty: path.join(dist, 'index.js'), 'monty-worker': path.join(dist, 'browserWorkerEntry.js') },
  outdir: out,
  bundle: true,
  format: 'esm',
  platform: 'browser',
  target: 'es2022',
  minify: true,
  legalComments: 'none',
  // the generated component has a Node-only branch (import('node:fs/promises')) behind a runtime isNode check
  external: ['node:*'],
  logLevel: 'warning',
});

for (const file of readdirSync(path.join(dist, 'component')).filter(f => f.endsWith('.wasm')))
  copyFileSync(path.join(dist, 'component', file), path.join(out, 'component', file));

const size = readdirSync(out, { recursive: true }).reduce((n, f) => {
  const full = path.join(out, f);
  return n + (statSync(full).isFile() ? statSync(full).size : 0);
}, 0);
console.log(`Monty vendored to ${path.relative(root, out)} (${(size / 1024 / 1024).toFixed(1)} MB)`);
