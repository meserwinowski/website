export function selectSources(branch, changes) {
  const cleanMain = branch === 'main' && changes === '';
  return { cleanMain, content: cleanMain ? 'preview' : 'main' };
}
