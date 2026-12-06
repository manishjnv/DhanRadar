import { buildArticleJsonLd } from './jsonld';
import type { InsightMeta } from './types';

const META: InsightMeta = {
  slug: 'demo',
  title: 'Demo title',
  summary: 'Demo summary.',
  keyPoints: ['a', 'b', 'c'],
  type: 'concept',
  layout: 'single',
  tags: [],
  author: 'DhanRadar',
  publishedAt: '2026-12-06',
  dataAsOf: '2026-12-06',
  status: 'live',
};

describe('buildArticleJsonLd', () => {
  it('builds an Article with the page facts', () => {
    const j = buildArticleJsonLd(META);
    expect(j['@type']).toBe('Article');
    expect(j.headline).toBe('Demo title');
    expect(j.description).toBe('Demo summary.');
    expect(j.datePublished).toBe('2026-12-06');
    expect(j.inLanguage).toBe('en-IN');
    expect(String(j.mainEntityOfPage)).toMatch(/\/insights\/demo$/);
    expect(j.author).toMatchObject({ '@type': 'Organization', name: 'DhanRadar' });
    expect(j.publisher).toMatchObject({ '@type': 'Organization', name: 'DhanRadar' });
  });

  it('dateModified falls back to publishedAt, prefers updatedAt', () => {
    expect(buildArticleJsonLd(META).dateModified).toBe('2026-12-06');
    expect(buildArticleJsonLd({ ...META, updatedAt: '2026-12-10' }).dateModified).toBe('2026-12-10');
  });

  it('has no rating or FAQ markup', () => {
    const s = JSON.stringify(buildArticleJsonLd(META));
    expect(s).not.toMatch(/aggregateRating|FAQPage|review/i);
  });
});
