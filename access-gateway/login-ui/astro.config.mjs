import { copyFile } from 'node:fs/promises';
import { defineConfig } from 'astro/config';
import tailwindcss from '@tailwindcss/vite';

export default defineConfig({
  srcDir: './access-gateway/login-ui',
  publicDir: './access-gateway/login-ui/public',
  outDir: './access-gateway/login-ui/dist',
  output: 'static',
  build: { format: 'directory', assets: 'login-assets', inlineStylesheets: 'never' },
  integrations: [{
    name: 'login-font-licenses',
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
