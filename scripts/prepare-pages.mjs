// Makes a published site ready for GitHub Pages under a sub-path (https://<org>.github.io/<repo>/):
//   node scripts/prepare-pages.mjs <site directory> <base path, e.g. /contraqctor-qc-browser/>
// - points <base href> at the sub-path, so the app and every relative link resolve under it
// - copies index.html to 404.html: Pages serves it for paths it does not have, so a deep link such as /tests/x boots the app
// - adds .nojekyll, so files and folders starting with an underscore (_framework) are served
// - removes the precompressed .br/.gz copies: Pages compresses by itself, and does not use them
import { copyFileSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from 'node:fs';
import path from 'node:path';

const [dir, base] = process.argv.slice(2);
if (!dir || !base || !base.startsWith('/') || !base.endsWith('/')) {
  console.error('usage: node scripts/prepare-pages.mjs <site directory> </base/path/>');
  process.exit(2);
}

const index = path.join(dir, 'index.html');
const html = readFileSync(index, 'utf8');
if (!/<base href="\/" \/>/.test(html)) {
  console.error('index.html has no <base href="/" />; nothing to point at the sub-path');
  process.exit(1);
}
writeFileSync(index, html.replace('<base href="/" />', `<base href="${base}" />`));
copyFileSync(index, path.join(dir, '404.html'));
writeFileSync(path.join(dir, '.nojekyll'), '');

let removed = 0;
const walk = d => {
  for (const name of readdirSync(d)) {
    const full = path.join(d, name);
    if (statSync(full).isDirectory()) walk(full);
    else if (/\.(br|gz)$/.test(name)) { rmSync(full); removed++; }
  }
};
walk(dir);
console.log(`prepared ${dir} for ${base} (404.html, .nojekyll, ${removed} precompressed files removed)`);
