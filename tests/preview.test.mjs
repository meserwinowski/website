import { once } from 'node:events';
import { resolve } from 'node:path';
import { afterAll, beforeAll, expect, it } from 'vitest';
import { createPreviewServer } from '../preview/server.mjs';
import { selectSources } from '../preview/sources.mjs';

it('pairs staged writing only with clean main, preserving published inputs for code previews', () => {
  expect(selectSources('main', '')).toEqual({ cleanMain: true, content: 'preview' });
  for (const [branch, changes] of [['feat/header', ''], ['main', '?? new'], ['main', 'M file'], ['', '']]) {
    expect(selectSources(branch, changes)).toEqual({ cleanMain: false, content: 'main' });
  }
});

let server, base;
beforeAll(async () => {
  server = createPreviewServer(resolve('dist'));
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  base = `http://127.0.0.1:${server.address().port}`;
});
afterAll(() => server?.close());

it('serves Astro index routes and static assets without caching a previous build', async () => {
  const page = await fetch(`${base}/projects?reload`);
  expect(page.status).toBe(200);
  expect(page.headers.get('cache-control')).toBe('no-store');
  expect(await page.text()).toBe(await (await fetch(`${base}/projects/`)).text());
  const icon = await fetch(`${base}/favicon.svg`, { method: 'HEAD' });
  expect(icon.headers.get('content-type')).toBe('image/svg+xml');
});

it('limits previews to built files and read-only requests', async () => {
  for (const path of ['/package.json', '/..%2Fserver.mjs', '/assets/']) {
    expect((await fetch(base + path)).status).toBe(404);
  }
  expect((await fetch(`${base}/%xx`)).status).toBe(400);
  expect((await fetch(base, { method: 'POST' })).status).toBe(405);
});
