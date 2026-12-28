import { randomUUID } from 'node:crypto';

export function selectSources(branch, changes) {
  const cleanMain = branch === 'main' && changes === '';
  return { cleanMain, content: cleanMain ? 'preview' : 'main' };
}

export function contentReceipt(review, code, head) {
  if (!review || Object.hasOwn(review, 'hold')) {
    const reason = !review ? 'Content publication is disabled.' :
      typeof review.reason === 'string' && /^[A-Za-z0-9][A-Za-z0-9 .,;:'/-]{0,159}$/.test(review.reason)
        ? review.reason : 'Held by content policy.';
    return `Flow review: ${JSON.stringify({ version: 1, type: 'held', reason })}`;
  }
  const { base, changed, deleted, withdrawn } = review;
  if (review.code !== code || review.head !== head || base === head ||
      ![code, base, head].every(id => typeof id === 'string' && /^[0-9a-f]{40}$/.test(id)) ||
      ![changed, deleted, withdrawn].every(n => Number.isSafeInteger(n) && n >= 0 && n <= 131072) ||
      !changed || deleted > changed) throw new Error('Invalid review for this build.');
  const label = `meserwinowski/website-content preview:${head.slice(0, 12)} -> main:${base.slice(0, 12)} | website:${code.slice(0, 12)} | ${changed} changed, ${deleted} deleted, ${withdrawn} withdrawn`;
  const record = { version: 1, type: 'content', code, base, head, changed, deleted, withdrawn, build: randomUUID() };
  return `${label}\nFlow review: ${JSON.stringify(record)}`;
}
