import { execFileSync } from 'node:child_process';
import {
  cpSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  symlinkSync,
  utimesSync,
  writeFileSync,
} from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { tmpdir } from 'node:os';
import { afterEach, describe, expect, it } from 'vitest';
import sharp from 'sharp';
import { assembleContent, exportContent } from '../scripts/content-pipeline.mjs';

const temporary = [];
afterEach(() => {
  for (const path of temporary.splice(0)) rmSync(path, { recursive: true, force: true });
});

function fixture(mode = 'production', parent = tmpdir()) {
  const root = mkdtempSync(join(parent, 'site-content-test-'));
  temporary.push(root);
  const source = join(root, 'input');
  cpSync(resolve('tests/fixtures/site'), source, { recursive: true });
  const manifest = JSON.parse(readFileSync(join(source, 'manifest.json'), 'utf8'));
  manifest.mode = mode;
  writeFileSync(join(source, 'manifest.json'), JSON.stringify(manifest));
  return { source, root: join(root, 'site'), manifest };
}

describe('production content assembly', () => {
  it('builds drafts and their images only for private previews, excluding unlisted archives', () => {
    const options = fixture();
    assembleContent({ ...options, mode: 'preview' });
    const exists = (file) => existsSync(join(options.root, file));
    expect(exists('src/content/projects/example-project.md')).toBe(true);
    expect(exists('src/content/pages/about.md')).toBe(true);
    expect(exists('public/assets/example-project/hero.png')).toBe(true);
    expect(exists('src/content/projects/private-draft.md')).toBe(true);
    expect(exists('src/content/projects/archived-project.md')).toBe(false);
    expect(exists('src/content/pages/archive/example-gift.md')).toBe(false);
    expect(exists('public/assets/gift')).toBe(false);
    expect(exists('public/assets/draft-only.svg')).toBe(true);
    const read = (file) =>
      JSON.parse(readFileSync(join(options.root, '.site-content', file), 'utf8'));
    expect(read('site.json').archivePages).toEqual([]);
    expect(read('provenance.json').mode).toBe('preview');
    expect(() => assembleContent({ ...fixture('demo'), mode: 'preview' })).toThrow(/demo fallback/);
  });

  it('renders draft links and badges privately and removes draft inputs on production assembly', () => {
    // Keep the isolated preview under the same project as Astro's installed components.
    mkdirSync('.astro', { recursive: true });
    const options = fixture('production', resolve('.astro'));
    const content = join(options.source, 'content');
    const page = 'pages/posts/notes.md';
    mkdirSync(join(content, 'pages/posts'));
    writeFileSync(join(content, page), '---\ntitle: Notes\nstatus: draft\n---\nPreview text.');
    options.manifest.documents.push({ path: page, assets: ['draft-only.svg'] });
    writeFileSync(join(options.source, 'manifest.json'), JSON.stringify(options.manifest));
    for (const name of ['pages/about.md', 'projects/example-project.md']) {
      const file = join(content, name);
      writeFileSync(file, readFileSync(file, 'utf8').replace('---', '---\ndraft: true'));
    }
    const exists = (name) => existsSync(join(options.root, name));
    const privateFiles = [
      `src/content/${page}`,
      'src/content/pages/about.md',
      'src/content/projects/example-project.md',
      'public/assets/example-project/hero.png',
      'public/assets/draft-only.svg',
    ];
    assembleContent({ ...options, mode: 'preview' });
    for (const name of privateFiles) expect(exists(name)).toBe(true);

    for (const name of ['src', 'astro.config.mjs', 'package.json', 'tsconfig.json']) {
      cpSync(resolve(name), join(options.root, name), {
        recursive: true,
        filter: (file) => file !== resolve('src/content'),
      });
    }
    execFileSync(process.execPath, [resolve('node_modules/astro/bin/astro.mjs'), 'build'], {
      cwd: options.root,
      stdio: 'pipe',
    });
    const output = (path) => readFileSync(join(options.root, 'dist', path), 'utf8');
    const index = output('drafts/index.html');
    for (const route of ['projects/private-draft', 'projects/example-project', 'about']) {
      expect(index).toContain(`href="/${route}/"`);
      expect(output(`${route}/index.html`)).toContain('data-status="draft"');
    }
    expect(output('projects/index.html')).toContain('href="/projects/private-draft/"');
    expect(output('index.html')).toContain('href="/drafts/"');
    expect(index).toContain('href="/drafts/posts/notes/"');
    expect(output('drafts/posts/notes/index.html')).toContain('Preview text.');
    expect(index).toContain('noindex, nofollow');
    expect(exists('dist/assets/draft-only.svg')).toBe(true);
    expect(exists('dist/sitemap-index.xml')).toBe(false);
    expect(output('rss.xml')).toContain('/projects/older-project/');
    expect(output('rss.xml')).not.toMatch(/projects\/(private-draft|example-project)\//);

    assembleContent(options);
    for (const name of privateFiles) expect(exists(name)).toBe(false);
    const site = JSON.parse(readFileSync(join(options.root, '.site-content/site.json'), 'utf8'));
    expect(site.publishedPages).not.toContain('about');
  }, 60000);

  it('refuses ambiguous draft flags instead of making the page public', () => {
    const options = fixture();
    const file = join(options.source, 'content/pages/about.md');
    writeFileSync(file, readFileSync(file, 'utf8').replace('---', '---\ndraft: "true"'));
    expect(() => assembleContent(options)).toThrow(/boolean draft flag/);
  });

  it('keeps a draft archive out of both builds, including its registry data and media', () => {
    const options = fixture();
    const file = join(options.source, 'content/pages/archive/example-gift.md');
    writeFileSync(file, readFileSync(file, 'utf8').replace('---', '---\nstatus: draft'));
    for (const mode of ['preview', 'production']) {
      assembleContent({ ...options, mode });
      expect(existsSync(join(options.root, 'public/assets/gift'))).toBe(false);
      const site = JSON.parse(readFileSync(join(options.root, '.site-content/site.json'), 'utf8'));
      expect(site.archivePages).toEqual([]);
      expect(site.publishedPages).toEqual(['about']);
    }
  });

  it('publishes only eligible content and assets and removes stale outputs', () => {
    const options = fixture();
    mkdirSync(join(options.root, 'public/assets'), { recursive: true });
    writeFileSync(join(options.root, 'public/assets/stale.svg'), 'old');
    assembleContent(options);
    expect(existsSync(join(options.root, 'src/content/projects/example-project.md'))).toBe(true);
    expect(existsSync(join(options.root, 'src/content/projects/archived-project.md'))).toBe(true);
    expect(existsSync(join(options.root, 'src/content/pages/archive/example-gift.md'))).toBe(true);
    expect(existsSync(join(options.root, 'src/content/projects/private-draft.md'))).toBe(false);
    expect(existsSync(join(options.root, 'public/assets/draft-only.svg'))).toBe(false);
    expect(existsSync(join(options.root, 'public/assets/stale.svg'))).toBe(false);
    expect(existsSync(join(options.root, 'public/assets/.embed-manifest.json'))).toBe(false);
  });

  it('keeps shared images when a published page also references them', () => {
    const options = fixture();
    options.manifest.documents[0].assets.push('draft-only.svg');
    writeFileSync(join(options.source, 'manifest.json'), JSON.stringify(options.manifest));
    assembleContent(options);
    expect(existsSync(join(options.root, 'public/assets/draft-only.svg'))).toBe(true);
  });

  it('refuses demo fallback for production without replacing existing inputs', () => {
    const options = fixture('demo');
    mkdirSync(join(options.root, 'src/content'), { recursive: true });
    writeFileSync(join(options.root, 'src/content/keeper.md'), 'existing');
    expect(() => assembleContent(options)).toThrow(/demo fallback/);
    expect(readFileSync(join(options.root, 'src/content/keeper.md'), 'utf8')).toBe('existing');
  });

  it.each(['../outside.svg', '/absolute.svg', 'missing.png', 'raw.heic', 'source.md'])(
    'rejects unsafe or missing image %s before replacing output',
    (asset) => {
      const options = fixture();
      options.manifest.documents[0].assets = [asset];
      if (asset === 'source.md')
        writeFileSync(join(options.source, 'assets/source.md'), 'Private source note');
      writeFileSync(join(options.source, 'manifest.json'), JSON.stringify(options.manifest));
      expect(() => assembleContent(options)).toThrow();
      expect(existsSync(join(options.root, 'src/content'))).toBe(false);
    }
  );

  it('fails if an explicitly published page is absent', () => {
    const options = fixture();
    options.manifest.documents = options.manifest.documents.filter(
      (document) => document.path !== 'pages/about.md'
    );
    writeFileSync(join(options.source, 'manifest.json'), JSON.stringify(options.manifest));
    expect(() => assembleContent(options)).toThrow(/Missing published page/);
  });

  it.skipIf(process.platform === 'win32')('refuses assets linked outside the snapshot', () => {
    const options = fixture();
    const outside = join(dirname(options.source), 'outside.png');
    writeFileSync(outside, 'private outside data');
    const image = join(options.source, 'assets/example-project/hero.png');
    rmSync(image);
    symlinkSync(outside, image);
    expect(() => assembleContent(options)).toThrow(/symlinks/);
    expect(existsSync(join(options.root, 'public/assets'))).toBe(false);
  });
});

describe('vault publishing export', () => {
  function vaultFixture() {
    const options = fixture();
    const vault = join(dirname(options.source), 'vault');
    mkdirSync(vault);
    cpSync(join(options.source, 'content'), vault, { recursive: true });
    cpSync(join(options.source, 'assets'), join(vault, 'assets'), { recursive: true });
    cpSync(join(options.source, 'site.json'), join(vault, 'site.json'));
    const destination = join(dirname(options.source), 'private');
    mkdirSync(join(destination, '.github'), { recursive: true });
    writeFileSync(join(destination, '.github/keeper'), 'keep');
    return { vaultDir: vault, destination };
  }

  it('exports phone photos and shared drawings from a draft for private preview only', async () => {
    const { vaultDir, destination } = vaultFixture();
    const drawings = join(dirname(vaultDir), 'drawings');
    const output = join(dirname(vaultDir), 'output');
    mkdirSync(drawings);
    mkdirSync(output);
    const note = join(vaultDir, 'projects/example-project.md');
    const photo = join(vaultDir, 'assets/phone.HEIC');
    const original = readFileSync('tests/fixtures/rotation.heic');
    writeFileSync(photo, original);
    writeFileSync(join(drawings, 'map.excalidraw.svg'), '<svg xmlns="http://www.w3.org/2000/svg"/>');
    const draft = readFileSync(note, 'utf8').replace('---', '---\ndraft: true');
    const text = `${draft}\n\t- list\n![[phone.HEIC|200]]\n![[map.excalidraw]]`;
    writeFileSync(note, text);
    const run = () =>
      execFileSync(
        process.execPath,
        ['scripts/content-pipeline.mjs', 'export', vaultDir, output, drawings],
        { env: { ...process.env, CONTENT_REPO_DIR: destination }, stdio: 'pipe' }
      );
    run();
    // Keep libvips from holding the fixture open during Windows cleanup.
    const image = sharp(readFileSync(join(output, 'assets/example-project/phone.webp')));
    const metadata = await image.metadata();
    expect(metadata).toMatchObject({ format: 'webp', width: 48, height: 96 });
    expect(metadata.exif).toBeUndefined();
    expect(metadata.orientation).toBeUndefined();
    const pixels = await image.removeAlpha().raw().toBuffer();
    expect(pixels[0]).toBeGreaterThan(pixels[2]);
    expect(pixels.at(-1)).toBeGreaterThan(pixels.at(-3));
    expect(existsSync(join(output, 'assets/example-project/phone.HEIC'))).toBe(false);
    expect(existsSync(join(output, 'assets/example-project/map.svg'))).toBe(true);
    const exported = readFileSync(join(output, 'content/projects/example-project.md'), 'utf8');
    expect(exported).toContain('\n  - list');
    expect(readFileSync(note, 'utf8')).toBe(text);
    expect(readFileSync(photo).equals(original)).toBe(true);
    expect(existsSync(join(destination, 'manifest.json'))).toBe(false);
    expect(() => run()).toThrow(/empty export directory/);

    const root = join(dirname(vaultDir), 'site');
    for (const mode of ['preview', 'production']) {
      assembleContent({ source: output, root, mode });
      for (const path of [
        'src/content/projects/example-project.md',
        'public/assets/example-project/phone.webp',
        'public/assets/example-project/map.svg',
      ]) {
        expect(existsSync(join(root, path))).toBe(mode === 'preview');
      }
    }
  });

  it('keeps the prior export intact when a referenced phone image cannot be decoded', async () => {
    const options = vaultFixture();
    const note = join(options.vaultDir, 'projects/example-project.md');
    writeFileSync(note, `${readFileSync(note, 'utf8')}\n![[broken.heif]]`);
    writeFileSync(join(options.vaultDir, 'assets/broken.heif'), 'invalid');
    writeFileSync(join(options.destination, 'manifest.json'), 'previous');
    await expect(exportContent(options)).rejects.toThrow(/conversion failed/);
    expect(readFileSync(join(options.destination, 'manifest.json'), 'utf8')).toBe('previous');
  });

  it('normalizes lists without changing fenced code or deleting checkout metadata', async () => {
    const options = vaultFixture();
    const note = join(options.vaultDir, 'projects/example-project.md');
    writeFileSync(
      note,
      `${readFileSync(note, 'utf8')}\n\t- nested\n\`\`\`text\n\tliteral\n\`\`\`\n`
    );
    await exportContent(options);
    const exported = readFileSync(
      join(options.destination, 'content/projects/example-project.md'),
      'utf8'
    );
    expect(exported).toContain('\n  - nested');
    expect(exported).toContain('\n\tliteral');
    expect(existsSync(join(options.destination, '.github/keeper'))).toBe(true);
    expect(existsSync(join(options.destination, 'content/projects/private-draft.md'))).toBe(true);
  });

  it('does not replace a prior export when required source content is missing', async () => {
    const options = vaultFixture();
    writeFileSync(join(options.destination, 'site.json'), 'previous');
    rmSync(join(options.vaultDir, 'pages'), { recursive: true });
    await expect(exportContent(options)).rejects.toThrow();
    expect(readFileSync(join(options.destination, 'site.json'), 'utf8')).toBe('previous');
  });

  it('validates unpublished notes against the same schema as Astro', async () => {
    const options = vaultFixture();
    const note = join(options.vaultDir, 'projects/private-draft.md');
    writeFileSync(note, readFileSync(note, 'utf8').replace('tags: [example]', 'tags: [123]'));
    writeFileSync(join(options.destination, 'site.json'), 'previous');
    await expect(exportContent(options)).rejects.toThrow(/tags/);
    expect(readFileSync(join(options.destination, 'site.json'), 'utf8')).toBe('previous');
  });

  it('reuses newer converted assets without restoring raw source bytes', async () => {
    const options = vaultFixture();
    await exportContent(options);
    const asset = join(options.destination, 'assets/private-draft/draft-only.svg');
    const cached = '<svg xmlns="http://www.w3.org/2000/svg"><text>Converted cache</text></svg>';
    writeFileSync(asset, cached);
    const old = new Date('2000-01-01');
    utimesSync(join(options.vaultDir, 'assets/draft-only.svg'), old, old);
    await exportContent(options);
    expect(readFileSync(asset, 'utf8')).toBe(cached);
  });
});
