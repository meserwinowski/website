import { randomUUID } from 'node:crypto';
import { createReadStream, readdirSync } from 'node:fs';
import { createServer } from 'node:http';
import { extname, join, relative, sep } from 'node:path';
import { pipeline } from 'node:stream';
import { fileURLToPath } from 'node:url';

const types = {
  html: 'text/html; charset=utf-8',
  css: 'text/css',
  js: 'text/javascript',
  json: 'application/json',
  xml: 'application/xml',
  txt: 'text/plain; charset=utf-8',
  svg: 'image/svg+xml',
  png: 'image/png',
  jpg: 'image/jpeg',
  jpeg: 'image/jpeg',
  webp: 'image/webp',
  avif: 'image/avif',
  woff2: 'font/woff2',
};

// Resolve requests against the build manifest, never a browser-supplied filesystem path.
export function createPreviewServer(root) {
  const instance = randomUUID();
  const files = new Map();
  for (const entry of readdirSync(root, { recursive: true, withFileTypes: true })) {
    if (!entry.isFile()) continue;
    const file = join(entry.parentPath, entry.name);
    const path = '/' + relative(root, file).split(sep).join('/');
    files.set(path, file);
    if (entry.name === 'index.html') {
      const route = path.slice(0, -'index.html'.length);
      files.set(route, file);
      if (route !== '/') files.set(route.slice(0, -1), file);
    }
  }

  return createServer((req, res) => {
    if (!['GET', 'HEAD'].includes(req.method)) return res.writeHead(405).end();
    res.setHeader('x-flow-instance', instance);
    let file;
    try {
      file = files.get(decodeURIComponent(req.url.split('?')[0]));
    } catch {
      return res.writeHead(400).end();
    }
    const status = file ? 200 : 404;
    file ??= files.get('/404.html');
    if (!file) return res.writeHead(404).end();
    res.writeHead(status, {
      'Content-Type': types[extname(file).slice(1)] ?? 'application/octet-stream',
      'Cache-Control': 'no-store',
      'X-Content-Type-Options': 'nosniff',
    });
    if (req.method === 'HEAD') return res.end();
    pipeline(createReadStream(file), res, () => {});
  });
}

if (fileURLToPath(import.meta.url) === process.argv[1]) {
  createPreviewServer(fileURLToPath(new URL('./dist/', import.meta.url))).listen(8080, '0.0.0.0');
}
