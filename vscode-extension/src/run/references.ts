/** Relative, in-workspace references only (the engine validates again). */
export function sanitizeReferences(refs: unknown): string[] {
  if (!Array.isArray(refs)) {
    return [];
  }
  const out: string[] = [];
  for (const ref of refs) {
    if (typeof ref !== 'string') {
      continue;
    }
    const clean = ref.trim().replace(/\\/g, '/');
    if (!clean || clean.startsWith('/') || /^[A-Za-z]:/.test(clean) || clean.split('/').includes('..')) {
      continue;
    }
    if (!out.includes(clean)) {
      out.push(clean);
    }
    if (out.length >= 50) {
      break;
    }
  }
  return out;
}
