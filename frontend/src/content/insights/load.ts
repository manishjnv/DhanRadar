import fs from 'node:fs';
import path from 'node:path';

/** Server-side only (uses fs). `server-only` package is not installed, so none is imported. */
export function loadInsightMarkdown(slug: string): string {
  if (!/^[a-z0-9-]+$/.test(slug)) throw new Error(`Invalid insight slug: ${slug}`);
  return fs.readFileSync(path.join(process.cwd(), 'src', 'content', 'insights', `${slug}.md`), 'utf8');
}
