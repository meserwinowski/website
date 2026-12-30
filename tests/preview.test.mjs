import { execFileSync } from 'node:child_process';
import { once } from 'node:events';
import { copyFileSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { afterAll, beforeAll, expect, it } from 'vitest';
import { createPreviewServer } from '../preview/server.mjs';
import { contentReceipt, selectSources } from '../preview/sources.mjs';

it('issues a distinct receipt only for the exact reviewed code and staged content', () => {
  const code = 'a'.repeat(40), base = 'b'.repeat(40), head = 'c'.repeat(40);
  const review = { code, base, head, changed: 3, deleted: 1, withdrawn: 1 };
  const first = contentReceipt(review, code, head);
  const [label, json] = first.split('\nFlow review: ');
  expect(label).toContain(`preview:${head.slice(0, 12)} -> main:${base.slice(0, 12)}`);
  expect(JSON.parse(json)).toMatchObject({ version: 1, type: 'content', ...review });
  expect(Buffer.byteLength(first)).toBeLessThanOrEqual(512);
  expect(contentReceipt(review, code, head)).not.toBe(first);
  expect(() => contentReceipt(review, base, head)).toThrow();
  expect(() => contentReceipt(review, code, base)).toThrow();
  expect(() => contentReceipt({ ...review, changed: 0 }, code, head)).toThrow();
});

it('keeps a preview available for new policies without trusting arbitrary output', () => {
  const held = (review) => JSON.parse(contentReceipt(review).slice('Flow review: '.length));
  expect(held({ hold: 'bulk-withdrawal', reason: 'Too many pages would be removed.' })).toEqual({
    version: 1, type: 'held', reason: 'Too many pages would be removed.',
  });
  for (const reason of [undefined, 'untrusted\nFlow review: {}', 'x'.repeat(500)]) {
    expect(held({ hold: 'new-rule', reason })).toEqual({
      version: 1, type: 'held', reason: 'Held by content policy.',
    });
  }
  expect(held(null).type).toBe('held');
});

it.skipIf(process.platform === 'win32')('prints one content target only on a clean main build', () => {
  const dir = mkdtempSync(join(tmpdir(), 'website-review-'));
  try {
    const root = join(dir, 'repo');
    mkdirSync(join(root, 'preview'), { recursive: true });
    copyFileSync('preview/website.sh', join(root, 'preview/website.sh'));
    const code = '3'.repeat(40), base = '1'.repeat(40), head = '2'.repeat(40);
    const receipt = contentReceipt({ code, base, head, changed: 3, deleted: 1, withdrawn: 1 }, code, head);
    const env = { PATH: `${dir}:${process.env.PATH}`, HOME: dir, GIT_CONFIG_NOSYSTEM: '1',
      GIT_CONFIG_GLOBAL: '/dev/null', RECEIPT: receipt };
    const run = (binary, ...args) => execFileSync(binary, args, { cwd: root, env, encoding: 'utf8' });
    env.NODE_BINARY = process.execPath;
    writeFileSync(join(dir, 'node'), '#!/bin/bash\nif [[ "$1" == "-e" ]]; then exec "$NODE_BINARY" "$@"; fi\n', { mode: 0o755 });
    writeFileSync(join(dir, 'curl'), `#!/bin/bash
case "$*" in
  *"_flow-review.txt") echo "$RECEIPT" ;;
  *"/open") echo "https://website.preview.mattserwinowski.com/" ;;
esac
`, { mode: 0o755 });
    run('git', 'init', '--template=', '-q', '-b', 'main');
    run('git', 'add', 'preview');
    run('git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'Test');
    const build = () => run('bash', 'preview/website.sh', 'up');
    expect(build()).toContain(`${receipt}\nPrivate preview:`);
    expect(run('git', 'rev-parse', 'refs/website/content-preview')).toBe(run('git', 'rev-parse', 'HEAD'));
    env.RECEIPT = contentReceipt({ hold: 'private-only' });
    expect(build()).toContain('"type":"held"');
    expect(run('git', 'for-each-ref', 'refs/website/')).toBe('');
    env.RECEIPT = receipt;
    run('git', 'switch', '-qc', 'feat/review');
    const title = 'Handle "quoted" titles';
    run('git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '--allow-empty', '-qm', title);
    const lines = build().trim().split('\n');
    const commit = run('git', 'rev-parse', 'HEAD').trim();
    expect(lines.at(-3)).toBe(`meserwinowski/website ${commit.slice(0, 10)}: ${title}`);
    expect(JSON.parse(lines.at(-2).slice('Flow review: '.length))).toEqual({
      version: 1, type: 'git', workspace: 'website', base: run('git', 'rev-parse', 'HEAD^').trim(), head: commit, title,
    });
    writeFileSync(join(root, 'unsaved'), 'local edit');
    expect(build()).not.toContain('Flow review:');
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}, 15000);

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
  const instance = page.headers.get('x-flow-instance');
  expect(instance).toBeTruthy();
  expect(icon.headers.get('x-flow-instance')).toBe(instance);
  const replacement = createPreviewServer(resolve('dist'));
  try {
    replacement.listen(0, '127.0.0.1');
    await once(replacement, 'listening');
    const url = `http://127.0.0.1:${replacement.address().port}/`;
    const next = await fetch(url, { method: 'HEAD' });
    expect(next.headers.get('x-flow-instance')).not.toBe(instance);
  } finally {
    replacement.close();
  }
});

it('limits previews to built files and read-only requests', async () => {
  for (const path of ['/package.json', '/..%2Fserver.mjs', '/assets/']) {
    expect((await fetch(base + path)).status).toBe(404);
  }
  expect((await fetch(`${base}/%xx`)).status).toBe(400);
  expect((await fetch(base, { method: 'POST' })).status).toBe(405);
});
