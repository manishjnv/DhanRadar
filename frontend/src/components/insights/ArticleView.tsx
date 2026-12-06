import * as React from 'react';
import Link from 'next/link';
import { DisclosureBundle } from '@/components/ui/DisclosureBundle';
import { CONFIGS } from '@/components/calculators/registry';
import type { Block, InsightMeta, ParsedArticle } from '@/features/articles/types';
import { Markdown } from './Markdown';
import { ArticleTabs } from './ArticleTabs';
import { CalculatorEmbed } from './CalculatorEmbed';
import { EmbedRenderer } from './blocks/EmbedRenderer';

const fmt = (iso: string) =>
  new Date(iso).toLocaleDateString('en-IN', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' });

const WIDE = new Set(['calculator', 'data-table', 'qa-cards', 'metal']);

function renderBlocks(blocks: readonly Block[]): React.ReactNode {
  const out: React.ReactNode[] = [];
  for (let i = 0; i < blocks.length; i++) {
    const b = blocks[i];
    if (b.kind === 'embed') {
      out.push(
        <div key={i} className="lg:col-span-12">
          <EmbedRenderer embed={b.embed} calculator={(slug) => <CalculatorEmbed slug={slug} />} />
        </div>,
      );
      continue;
    }
    const next = blocks[i + 1];
    if (next && next.kind === 'embed' && !WIDE.has(next.embed.name)) {
      out.push(
        <div key={i} className="lg:col-span-5">
          <Markdown text={b.text} />
        </div>,
        <div key={`${i}e`} className="lg:col-span-7">
          <EmbedRenderer embed={next.embed} calculator={(slug) => <CalculatorEmbed slug={slug} />} />
        </div>,
      );
      i++;
    } else {
      out.push(
        <div key={i} className="max-w-[75ch] lg:col-span-12">
          <Markdown text={b.text} />
        </div>,
      );
    }
  }
  return <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">{out}</div>;
}

export function ArticleView({ meta, article }: { meta: InsightMeta; article: ParsedArticle }) {
  return (
    <article className="mx-auto w-full max-w-[1440px]">
      <nav aria-label="Breadcrumb" className="mb-2 flex items-center gap-1.5 text-caption text-ink-muted">
        <Link href="/insights" className="font-semibold text-ink-secondary hover:text-ink">
          Insights
        </Link>
        <span aria-hidden="true">›</span>
        <span>{meta.title}</span>
      </nav>

      <header className="mb-4 grid grid-cols-1 gap-4 lg:grid-cols-12">
        <div className="lg:col-span-7">
          <h1 className="font-serif text-h1 text-ink">{meta.title}</h1>
          <p className="mt-2 max-w-[75ch] text-body text-ink-secondary">{meta.summary}</p>
          <p className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-caption text-ink-muted">
            <span>{meta.author}</span>
            <span aria-hidden="true">·</span>
            <span className="font-mono">Published {fmt(meta.publishedAt)}</span>
            {meta.updatedAt && (
              <>
                <span aria-hidden="true">·</span>
                <span className="font-mono">Updated {fmt(meta.updatedAt)}</span>
              </>
            )}
            <span aria-hidden="true">·</span>
            <span className="font-mono">Data as of {/^\d{4}-\d{2}-\d{2}$/.test(meta.dataAsOf) ? fmt(meta.dataAsOf) : meta.dataAsOf}</span>
            {meta.status === 'draft' && (
              <span className="rounded-full bg-royal/10 px-2 py-0.5 text-micro font-medium text-royal">Draft</span>
            )}
          </p>
        </div>
        <aside aria-label="Key points" className="rounded-lg border border-line bg-surface p-3 lg:col-span-5">
          <h2 className="text-h3 font-medium text-ink">Key points</h2>
          <ul className="mt-1 list-disc space-y-1 pl-5 text-small text-ink-secondary">
            {meta.keyPoints.map((k) => (
              <li key={k}>{k}</li>
            ))}
          </ul>
        </aside>
      </header>

      <div className="space-y-4">
        {article.intro.length > 0 && renderBlocks(article.intro)}
        {meta.layout === 'tabs' ? (
          <ArticleTabs
            sections={article.sections.map((s) => ({ id: s.id, title: s.title, content: renderBlocks(s.blocks) }))}
          />
        ) : (
          article.sections.map((s) => (
            <section key={s.id} id={s.id} className="space-y-2">
              <h2 className="text-h2 text-ink">{s.title}</h2>
              {renderBlocks(s.blocks)}
            </section>
          ))
        )}
      </div>

      <footer className="mt-6 space-y-3">
        <DisclosureBundle
          disclosure="Figures on this page are illustrations or public data. They are not a forecast."
          notAdvice="Educational information, not investment advice."
        />
        <nav aria-label="Related" className="flex flex-wrap items-center gap-x-4 gap-y-1 text-small">
          <span className="text-ink-muted">Related</span>
          {meta.relatedCalculators?.map((slug) => (
            <Link key={slug} href={`/calculators/${slug}`} className="text-royal underline underline-offset-2">
              {CONFIGS[slug]?.name ?? slug}
            </Link>
          ))}
          {meta.relatedConcepts?.map((slug) => (
            <Link key={slug} href={`/learn/concepts/${slug}`} className="text-royal underline underline-offset-2">
              {slug.replace(/-/g, ' ')}
            </Link>
          ))}
          <Link href="/methodology" className="text-royal underline underline-offset-2">
            Methodology
          </Link>
        </nav>
      </footer>
    </article>
  );
}
