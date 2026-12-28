import { execFileSync } from 'node:child_process';
import { cpSync, existsSync, lstatSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { contentReceipt, selectSources } from './sources.mjs';

if (process.platform !== 'linux') throw new Error('Run the preview inside the Linux website VM.');

const scratch = mkdtempSync(join(tmpdir(), 'website-preview-'));
const site = join(scratch, 'source');
const image = join(scratch, 'image');
const runtime = join(image, 'runtime');

try {
  mkdirSync(site);
  mkdirSync(runtime, { recursive: true });
  const git = (...args) => execFileSync('git', args, { encoding: 'utf8' }).trim();
  const branch = git('branch', '--show-current');
  const { cleanMain, content } = selectSources(
    branch,
    git('status', '--porcelain', '--untracked-files=all')
  );
  execFileSync('python3', ['-IB', 'preview/checkout.py', scratch, content], { stdio: 'inherit' });
  // A feature branch or unsaved edits are exactly what the user is previewing.
  const code = cleanMain ? join(scratch, 'website') : process.cwd();
  console.log(
    cleanMain
      ? 'Building latest main.'
      : `Building working tree at ${git('rev-parse', '--short', 'HEAD')} including edits.`
  );
  for (const path of [
    'package.json',
    'package-lock.json',
    'astro.config.mjs',
    'tsconfig.json',
    '.github/workflows/deploy.yml',
    'scripts',
    'src',
    'tests',
    'worker/src',
    'preview/server.mjs',
    'preview/sources.mjs',
    'preview/website.sh',
    'public/.well-known/security.txt',
    'public/favicon.svg',
    'public/robots.txt',
  ]) {
    cpSync(join(code, path), join(site, path), {
      recursive: true,
      filter: (file) =>
        resolve(file) !== join(code, 'src/content') &&
        !/(^|\/)(\.env[^/]*|deploy\.env|node_modules)$/.test(file) &&
        !lstatSync(file).isSymbolicLink(),
    });
  }
  const env = {
    ...process.env,
    ASTRO_TELEMETRY_DISABLED: '1',
    CONTENT_REPO_DIR: join(scratch, 'website-content'),
  };
  const npm = (...args) =>
    execFileSync('npm', args, {
      cwd: site,
      stdio: 'inherit',
      env,
    });
  npm('ci', '--prefer-offline', '--no-audit', '--no-fund');
  npm('run', 'demo');
  npm('test');
  // Never package the fixture build. Real content gets fresh Astro caches and output.
  for (const dir of ['dist', '.astro']) rmSync(join(site, dir), { recursive: true, force: true });
  execFileSync(process.execPath, ['scripts/content-pipeline.mjs', 'preview'], {
    cwd: site,
    env,
    stdio: 'inherit',
  });
  npm('run', 'build');

  // Reuse the guest's executable and loader paths. Nothing is fetched by Docker.
  const install = (source, target) =>
    execFileSync('install', ['-D', '-m', '0755', realpathSync(source), join(runtime, target)]);
  install(process.execPath, 'node');
  const libraries = execFileSync('ldd', [process.execPath], { encoding: 'utf8' });
  for (const word of libraries.split(/\s+/)) {
    if (!word.startsWith('/')) continue;
    const file = resolve(word);
    install(file, file);
  }
  cpSync('preview/Dockerfile', join(image, 'Dockerfile'));
  cpSync(join(site, 'preview/server.mjs'), join(image, 'server.mjs'));
  cpSync(join(site, 'dist'), join(image, 'dist'), { recursive: true });
  if (cleanMain) {
    const path = join(scratch, 'review.json');
    const review = existsSync(path) ? JSON.parse(readFileSync(path, 'utf8')) : null;
    const receipt = contentReceipt(review, git('-C', code, 'rev-parse', 'HEAD'),
      git('-C', env.CONTENT_REPO_DIR, 'rev-parse', 'HEAD'));
    writeFileSync(join(image, 'dist', '_flow-review.txt'), receipt, { flag: 'wx' });
  }
  cpSync('preview/compose.yaml', join(image, 'compose.yaml'));
  execFileSync(
    'docker',
    [
      'compose',
      '--project-name',
      'flow-website-preview',
      '--file',
      join(image, 'compose.yaml'),
      'up',
      '--build',
      '--detach',
      '--wait',
      '--wait-timeout',
      '45',
    ],
    { stdio: 'inherit' }
  );
} finally {
  rmSync(scratch, { recursive: true, force: true });
}
