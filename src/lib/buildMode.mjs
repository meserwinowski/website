import { existsSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';

const provenance = resolve(process.cwd(), '.site-content/provenance.json');
export const isPreview =
  existsSync(provenance) && JSON.parse(readFileSync(provenance, 'utf8')).mode === 'preview';
