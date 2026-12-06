import type { InsightMeta } from './types';

// Same value as SITE_URL in features/mf/fundMetadata (a feature must not import another feature).
const SITE_URL = (process.env.NEXT_PUBLIC_SITE_URL || 'https://dhanradar.com').replace(/\/$/, '');

/** schema.org Article. Only facts that are on the page: no ratings, no FAQ markup. */
export function buildArticleJsonLd(meta: InsightMeta): Record<string, unknown> {
  const org = { '@type': 'Organization', name: 'DhanRadar', url: SITE_URL };
  return {
    '@context': 'https://schema.org',
    '@type': 'Article',
    headline: meta.title,
    description: meta.summary,
    datePublished: meta.publishedAt,
    dateModified: meta.updatedAt ?? meta.publishedAt,
    author: org,
    publisher: org,
    mainEntityOfPage: `${SITE_URL}/insights/${meta.slug}`,
    inLanguage: 'en-IN',
  };
}
