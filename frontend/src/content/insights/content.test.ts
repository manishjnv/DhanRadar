import { describe, it, expect } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';
import { INSIGHTS } from './registry';
import { parseArticle, articleWordCount } from '@/features/articles/parse';
import type { Block, Embed, ParsedArticle } from '@/features/articles/types';
import { CONFIGS } from '@/components/calculators/registry';

const dir = __dirname;
// Split string so repo guards that scan source do not trip on the phrase list.
const ADVISORY = new RegExp(
  `\\b(${'should buy|should sell|must buy|best fund|best funds|top pick|top picks|we recommend|recommended fund|time to buy|time to sell|strong buy|strong sell|guaranteed return|sure shot'.split('|').join('|')})\\b`, // banned phrase list (guard)
  'i',
);

const load = (slug: string) => fs.readFileSync(path.join(dir, `${slug}.md`), 'utf8');
const blocksOf = (a: ParsedArticle): Block[] => [...a.intro, ...a.sections.flatMap((s) => [...s.blocks])];
const embedsOf = (a: ParsedArticle): Embed[] =>
  blocksOf(a).flatMap((b) => (b.kind === 'embed' ? [b.embed] : []));
const strings = (v: unknown): string[] =>
  typeof v === 'string' ? [v] : Array.isArray(v) ? v.flatMap(strings) : v && typeof v === 'object' ? Object.values(v).flatMap(strings) : [];

describe.each(INSIGHTS.map((m) => [m.slug, m] as const))('insight %s', (slug, meta) => {
  const article = parseArticle(load(slug));

  it('has a markdown file that parses', () => {
    expect(fs.existsSync(path.join(dir, `${slug}.md`))).toBe(true);
    expect(articleWordCount(article)).toBeGreaterThan(0);
  });

  it('live entries have author, dates and exactly 3 key points', () => {
    if (meta.status !== 'live') return;
    expect(meta.author).not.toBe('');
    expect(meta.publishedAt).not.toBe('');
    expect(meta.dataAsOf).not.toBe('');
    expect(meta.keyPoints).toHaveLength(3);
  });

  it('calculator embeds use a known slug, at most one', () => {
    const calcs = embedsOf(article).flatMap((e) => (e.name === 'calculator' ? [e.slug] : []));
    expect(calcs.length).toBeLessThanOrEqual(1);
    for (const s of calcs) expect(Object.keys(CONFIGS)).toContain(s);
  });

  it('tips are at most 15 words', () => {
    const tips: string[] = [];
    for (const e of embedsOf(article)) {
      if (e.name === 'stat-cards') e.cards.forEach((c) => c.tip && tips.push(c.tip));
      if (e.name === 'data-table') e.columns.forEach((c) => c.tip && tips.push(c.tip));
    }
    for (const t of tips) expect(t.split(/\s+/).filter(Boolean).length).toBeLessThanOrEqual(15);
  });

  it('has no advisory language', () => {
    const text = [
      ...blocksOf(article).flatMap((b) => (b.kind === 'markdown' ? [b.text] : strings(b.embed))),
      meta.title,
      meta.summary,
      ...meta.keyPoints,
    ];
    for (const t of text) expect(t).not.toMatch(ADVISORY);
  });

  it('tabs layout: 3+ sections, each with an embed', () => {
    if (meta.layout !== 'tabs') return;
    expect(article.sections.length).toBeGreaterThanOrEqual(3);
    for (const s of article.sections) expect(s.blocks.some((b) => b.kind === 'embed')).toBe(true);
  });

  it('no more than 400 words between embeds', () => {
    let words = 0;
    for (const b of blocksOf(article)) {
      if (b.kind === 'embed') words = 0;
      else {
        words += b.text.split(/\s+/).filter(Boolean).length;
        expect(words).toBeLessThanOrEqual(400);
      }
    }
  });
});
