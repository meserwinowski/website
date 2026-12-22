import { defineConfig } from 'astro/config';
import staging from '../astro.config.mjs';

export default defineConfig({
  ...staging,
  srcDir: './access-gateway/staging/cloudflare',
  publicDir: './access-gateway/staging/cloudflare/public',
  outDir: './access-gateway/staging/cloudflare/dist',
});
