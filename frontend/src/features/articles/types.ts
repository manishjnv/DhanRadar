/**
 * Insights (data-rich articles) — the shared contract.
 *
 * An article is one markdown file in `src/content/insights/<slug>.md` plus one entry in
 * `src/content/insights/registry.ts`. Interactive parts are fenced code blocks with the
 * language `embed` that hold ONE JSON object; `name` selects a block from the allow-list
 * below. Content can never run code: an unknown `name` fails the content test.
 *
 * Compliance (binding): public figures and plain arithmetic only. No advisory verbs, no
 * DhanRadar numeric score. Every figure block carries a source and an as-of date.
 */

export type InsightLayout = 'single' | 'tabs';
export type InsightStatus = 'draft' | 'live';
export type InsightType = 'tool-explainer' | 'data-series' | 'comparison' | 'concept' | 'chart-card';

export interface InsightMeta {
  slug: string;
  title: string;
  /** One-sentence answer shown under the title and used as the meta description. */
  summary: string;
  /** Three short bullets for skim readers. */
  keyPoints: readonly string[];
  type: InsightType;
  layout: InsightLayout;
  tags: readonly string[];
  author: string;
  /** ISO dates (YYYY-MM-DD). */
  publishedAt: string;
  updatedAt?: string;
  dataAsOf: string;
  status: InsightStatus;
  /** Calculator slugs and concept slugs this article links to ("Related"). */
  relatedCalculators?: readonly string[];
  relatedConcepts?: readonly string[];
}

/** Common fields of every figure-bearing block. */
interface Sourced {
  /** Where the figures come from, e.g. "AMFI" or "Arithmetic from the stated inputs". */
  source: string;
  /** ISO date or a plain phrase such as "Illustration, not market data". */
  asOf: string;
}

export interface StatCardsEmbed extends Sourced {
  name: 'stat-cards';
  /** 2 to 4 cards. `tip` is a tooltip of at most 15 words. */
  cards: readonly { label: string; value: string; note?: string; tip?: string }[];
}

export interface ChartEmbed extends Sourced {
  name: 'chart';
  kind: 'line' | 'bar';
  /** States the finding, not the topic. */
  title: string;
  xLabel: string;
  yLabel: string;
  /** Printed after each value in tooltips and the table view, e.g. "%", " lakh". */
  unit?: string;
  /** Category labels on the x axis; every series has one value for each. */
  x: readonly string[];
  /** 1 to 4 series. */
  series: readonly { label: string; values: readonly number[] }[];
}

export interface DataTableEmbed extends Sourced {
  name: 'data-table';
  title: string;
  /** `numeric` right-aligns the column and sorts it as numbers. `tip` ≤ 15 words. */
  columns: readonly { key: string; label: string; numeric?: boolean; tip?: string }[];
  rows: readonly Record<string, string | number>[];
}

export interface CalloutEmbed {
  name: 'callout';
  tone: 'takeaway' | 'limits' | 'example' | 'definition';
  title: string;
  /** Plain text (no markdown). */
  body: string;
}

export interface QaCardsEmbed {
  name: 'qa-cards';
  items: readonly { q: string; a: string }[];
}

export interface CalculatorEmbed {
  name: 'calculator';
  /** A key of CONFIGS in `components/calculators/registry.ts`. At most one per article. */
  slug: string;
}

/** Gold and silver explorer blocks. All read one static data file; no input from content. */
export const METAL_VIEWS = [
  'chooser', 'price', 'now', 'calculator', 'decades', 'below-peak', 'months', 'heatmap', 'hindsight', 'range',
] as const;
export interface MetalEmbed {
  name: 'metal';
  view: (typeof METAL_VIEWS)[number];
}

export type Embed =
  | MetalEmbed
  | StatCardsEmbed
  | ChartEmbed
  | DataTableEmbed
  | CalloutEmbed
  | QaCardsEmbed
  | CalculatorEmbed;

export const EMBED_NAMES = [
  'stat-cards',
  'chart',
  'data-table',
  'callout',
  'qa-cards',
  'calculator',
  'metal',
] as const satisfies readonly Embed['name'][];

/** One piece of an article body, in reading order. */
export type Block = { kind: 'markdown'; text: string } | { kind: 'embed'; embed: Embed };

export interface ArticleSection {
  /** URL-safe id from the heading text ("The data" -> "the-data"); the tab's hash link. */
  id: string;
  title: string;
  blocks: readonly Block[];
}

export interface ParsedArticle {
  /** Blocks before the first second-level heading (may be empty). */
  intro: readonly Block[];
  /** One entry for each `## ` heading. In the `tabs` layout each is one tab. */
  sections: readonly ArticleSection[];
}
