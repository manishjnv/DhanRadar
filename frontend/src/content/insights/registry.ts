import type { InsightMeta } from '@/features/articles/types';

export const INSIGHTS: readonly InsightMeta[] = [
  {
    slug: 'step-up-sip-explained',
    title: 'How a step-up SIP changes the final amount',
    summary:
      'A SIP that rises by a fixed percent each year ends with a larger amount than a flat SIP, mostly because more money goes in.',
    keyPoints: [
      'At an assumed 12% a year for 20 years, a flat ₹10,000 SIP reaches about ₹99.9 lakh.',
      'A 5% yearly step-up reaches about ₹137.4 lakh and a 10% step-up about ₹198.9 lakh.',
      'The step-up does not change the rate. The total invested rises from ₹24.0 lakh to ₹39.7 lakh or ₹68.7 lakh.',
    ],
    type: 'tool-explainer',
    layout: 'tabs',
    tags: ['sip', 'calculators'],
    author: 'DhanRadar',
    publishedAt: '2026-12-06',
    dataAsOf: '2026-12-06',
    status: 'draft',
    relatedCalculators: ['step-up-sip', 'sip'],
  },
];

export function getInsight(slug: string): InsightMeta | undefined {
  return INSIGHTS.find((a) => a.slug === slug);
}

const byDateDesc = (a: InsightMeta, b: InsightMeta) => b.publishedAt.localeCompare(a.publishedAt);

export function liveInsights(): InsightMeta[] {
  return INSIGHTS.filter((a) => a.status === 'live').sort(byDateDesc);
}

export function visibleInsights(): InsightMeta[] {
  const drafts = process.env.NODE_ENV !== 'production' || process.env.NEXT_PUBLIC_INSIGHTS_DRAFTS === '1';
  return INSIGHTS.filter((a) => a.status === 'live' || drafts).sort(byDateDesc);
}
