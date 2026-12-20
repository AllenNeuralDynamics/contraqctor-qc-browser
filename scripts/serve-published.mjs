// Serves a `dotnet publish` output the way a production static host must: precompressed .br/.gz files, the right
// MIME types (the browser refuses wasm without application/wasm), and a fallback to index.html for app routes.
// The browser tests use it to check a published build, with the fixture data mounted next to the app.
//
//   dotnet publish src/Qc.App -c Release -o publish
//   node scripts/serve-published.mjs publish/wwwroot 8080                                  the app
//   node scripts/serve-published.mjs publish/wwwroot 8080 --mount fixtures=tests/fixtures  the app, and the fixtures at /fixtures/
//   node scripts/serve-published.mjs ../qc-out 8081 --data --cors                          a data folder for ?root=, readable from another port
//
// --data serves a plain folder: a missing file is a 404 (no index.html fallback), as on S3.
// --cors adds Access-Control-Allow-Origin: * so an app on another origin can read the files.
import { createServer } from 'node:http';
import { existsSync, createReadStream, statSync } from 'node:fs';
import path from 'node:path';

const args = process.argv.slice(2);
const flags = new Set(args.filter(a => a === '--data' || a === '--cors'));
const mounts = [];
const positional = [];
for (let i = 0; i < args.length; i++) {
  if (args[i] === '--mount') {
    const [prefix, folder] = args[++i].split('=');
    mounts.push({ prefix: '/' + prefix.replace(/^\/|\/$/g, '') + '/', root: path.resolve(folder) });
  } else if (!flags.has(args[i])) {
    positional.push(args[i]);
  }
}

const root = path.resolve(positional[0] ?? 'publish/wwwroot');
const port = Number(positional[1] ?? 8080);

const types = {
  '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.mjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8', '.json': 'application/json', '.wasm': 'application/wasm', '.svg': 'image/svg+xml',
  '.png': 'image/png', '.ico': 'image/x-icon', '.dll': 'application/octet-stream', '.dat': 'application/octet-stream',
  '.parquet': 'application/octet-stream', '.pdb': 'application/octet-stream', '.map': 'application/json', '.txt': 'text/plain',
  '.csv': 'text/csv', '.mp4': 'video/mp4', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
};

const inside = (folder, file) => file === folder || file.startsWith(folder + path.sep);

function resolve(urlPath) {
  const clean = decodeURIComponent(urlPath.split('?')[0]);
  for (const mount of mounts) {
    if (clean.startsWith(mount.prefix)) {
      const file = path.resolve(mount.root, '.' + clean.slice(mount.prefix.length - 1));
      return inside(mount.root, file) && existsSync(file) && statSync(file).isFile() ? file : null;
    }
  }
  const file = path.resolve(root, '.' + clean);
  if (inside(root, file) && existsSync(file) && statSync(file).isFile()) return file;
  // a path with an extension is a missing file; anything else is an app route (a data folder has no routes)
  return flags.has('--data') || path.extname(clean) ? null : path.join(root, 'index.html');
}

createServer((request, response) => {
  const cors = flags.has('--cors') ? { 'access-control-allow-origin': '*' } : {};
  if (request.method === 'OPTIONS') {
    response.writeHead(204, { ...cors, 'access-control-allow-methods': 'GET, HEAD', 'access-control-allow-headers': '*' });
    return response.end();
  }

  const file = resolve(request.url ?? '/');
  if (!file) {
    response.writeHead(404, { 'content-type': 'text/plain', ...cors });
    return response.end('not found');
  }

  const accepts = request.headers['accept-encoding'] ?? '';
  const encoding = /\bbr\b/.test(accepts) && existsSync(file + '.br') ? 'br' : /\bgzip\b/.test(accepts) && existsSync(file + '.gz') ? 'gzip' : null;
  const served = encoding ? file + (encoding === 'br' ? '.br' : '.gz') : file;
  const fingerprinted = /\.[a-z0-9]{10}\.(js|wasm|dll|dat|css)$/i.test(file);

  const headers = {
    'content-type': types[path.extname(file).toLowerCase()] ?? 'application/octet-stream',
    'content-length': statSync(served).size,
    'cache-control': fingerprinted ? 'public, max-age=31536000, immutable' : 'no-cache',
    vary: 'Accept-Encoding',
    ...cors,
  };
  if (encoding) headers['content-encoding'] = encoding;
  response.writeHead(200, headers);
  if (request.method === 'HEAD') return response.end();
  createReadStream(served).pipe(response);
}).listen(port, '127.0.0.1', () => console.log(`serving ${root} at http://127.0.0.1:${port}/`));
