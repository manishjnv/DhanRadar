import { liveInsights } from '@/content/insights/registry';
import { SITE_URL } from '@/features/mf/fundMetadata';

export const dynamic = 'force-static';

const esc = (s: string) =>
  s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&apos;');

export function GET(): Response {
  const items = liveInsights()
    .map((a) => {
      const link = `${SITE_URL}/insights/${a.slug}`;
      return `<item><title>${esc(a.title)}</title><link>${esc(link)}</link><guid>${esc(link)}</guid><description>${esc(a.summary)}</description><pubDate>${new Date(a.publishedAt).toUTCString()}</pubDate></item>`;
    })
    .join('');
  const xml = `<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>DhanRadar Insights</title><link>${esc(`${SITE_URL}/insights`)}</link><description>${esc('Data-rich explainers on mutual funds and personal finance. Educational, not investment advice.')}</description>${items}</channel></rss>`;
  return new Response(xml, { headers: { 'Content-Type': 'application/rss+xml; charset=utf-8' } });
}
