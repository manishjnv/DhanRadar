import Link from 'next/link';
import type { Metadata } from 'next';
import { MaybeShell } from '@/components/ui/MaybeShell';
import { EmptyState } from '@/components/ui/EmptyState';
import { visibleInsights } from '@/content/insights/registry';

const DESCRIPTION =
  'Data-rich explainers on SIPs, funds and markets, with public figures and plain arithmetic. Educational, not investment advice.';

export const metadata: Metadata = {
  title: 'Insights — DhanRadar',
  description: DESCRIPTION,
  openGraph: {
    title: 'Insights — DhanRadar',
    description: DESCRIPTION,
    type: 'website',
    siteName: 'DhanRadar',
    images: ['/opengraph-image.png'],
  },
};

const TYPE_LABEL: Record<string, string> = {
  'tool-explainer': 'Tool explainer',
  'data-series': 'Data series',
  comparison: 'Comparison',
  concept: 'Concept',
  'chart-card': 'Chart',
};

export default function InsightsPage() {
  const items = visibleInsights();
  return (
    <MaybeShell maxWidth="wide">
      <h1 className="text-h1 text-ink">Insights</h1>
      <p className="mb-4 mt-1 text-body text-ink-secondary">
        Data-rich explainers. Educational, not investment advice.
      </p>
      {items.length === 0 ? (
        <EmptyState title="No articles yet" description="New explainers appear here." />
      ) : (
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
          {items.map((a) => (
            <Link
              key={a.slug}
              href={`/insights/${a.slug}`}
              className="block rounded-lg border border-line bg-surface p-3 hover:border-royal focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-royal/40"
            >
              <div className="flex items-center gap-2 text-caption text-ink-muted">
                <span>{TYPE_LABEL[a.type] ?? a.type}</span>
                {a.status === 'draft' && (
                  <span className="rounded-full bg-royal/10 px-2 py-0.5 text-micro font-medium text-royal">Draft</span>
                )}
              </div>
              <h2 className="mt-1 text-h3 font-medium text-ink">{a.title}</h2>
              <p className="mt-1 text-small text-ink-secondary">{a.summary}</p>
              <p className="mt-2 font-mono text-caption text-ink-muted">
                {new Date(a.publishedAt).toLocaleDateString('en-IN', {
                  day: 'numeric',
                  month: 'short',
                  year: 'numeric',
                  timeZone: 'UTC',
                })}
              </p>
            </Link>
          ))}
        </div>
      )}
    </MaybeShell>
  );
}
