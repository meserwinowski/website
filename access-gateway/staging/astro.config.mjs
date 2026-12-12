import { copyFile } from 'node:fs/promises';
import { defineConfig } from 'astro/config';
import tailwindcss from '@tailwindcss/vite';

export default defineConfig({
  srcDir: './access-gateway/staging',
  publicDir: './access-gateway/staging/public',
  outDir: './access-gateway/staging/dist',
  build: { assets: 'login-assets', inlineStylesheets: 'never' },
  integrations: [{
    name: 'staging-font-licenses',
    hooks: {
      'astro:build:done': ({ dir }) => Promise.all(['inter', 'jetbrains-mono'].map((font) =>
        copyFile(
          new URL(import.meta.resolve(`@fontsource-variable/${font}/LICENSE`)),
          new URL(`login-assets/${font}-OFL.txt`, dir),
        ),
      )),
    },
  }],
  vite: {
    build: { assetsInlineLimit: 0 },
    plugins: [tailwindcss()],
  },
});
