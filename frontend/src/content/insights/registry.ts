import type { InsightMeta } from '@/features/articles/types';

export const INSIGHTS: readonly InsightMeta[] = [
  {
    slug: 'gold-silver-50-years',
    title: 'Gold and silver in rupees: 50 years of gains, falls and long waits',
    summary:
      '50 years of gold and silver prices in rupees: long-run growth, the deepest falls, month patterns and why hindsight misleads. Educational, not advice.',
    keyPoints: [
      '₹10,000 in gold in January 1975 became about ₹25.1 lakh by November 2026. Almost half of that yearly growth came from the falling rupee.',
      'Gold once fell 45% in rupees and took almost 7 years to return. Silver fell 83% and took 24 years.',
      'Month patterns are weak, hindsight misleads, and the range of what came next in the past is wide.',
    ],
    type: 'data-series',
    layout: 'single',
    tags: ['gold', 'silver', 'price history'],
    author: 'DhanRadar',
    publishedAt: '2026-12-06',
    dataAsOf: 'November 2026',
    status: 'live',
    relatedCalculators: ['lumpsum', 'sip', 'inflation-adjusted-return'],
  },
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
