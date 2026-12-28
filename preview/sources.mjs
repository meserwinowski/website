import { randomUUID } from 'node:crypto';

export function selectSources(branch, changes) {
  const cleanMain = branch === 'main' && changes === '';
  return { cleanMain, content: cleanMain ? 'preview' : 'main' };
}

export function contentReceipt(review, code, head) {
  if (!review) return 'Content preview only: disabled';
  if (['archive', 'mixed', 'stale-base', 'unchanged', 'private-only', 'unavailable'].includes(review.hold))
    return `Content preview only: ${review.hold}`;
  const { base, changed, deleted, withdrawn } = review;
  if (review.code !== code || review.head !== head || base === head ||
      ![code, base, head].every(id => typeof id === 'string' && /^[0-9a-f]{40}$/.test(id)) ||
      ![changed, deleted, withdrawn].every(n => Number.isSafeInteger(n) && n >= 0 && n <= 131072) ||
      !changed || deleted > changed) throw new Error('Invalid review for this build.');
  return `Website content review: ${code} ${base} ${head} ${changed} ${deleted} ${withdrawn} ${randomUUID()}`;
}
