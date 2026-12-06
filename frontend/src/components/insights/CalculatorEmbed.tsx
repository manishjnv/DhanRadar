'use client';

import Link from 'next/link';
import { EmptyState } from '@/components/ui/EmptyState';
import { CalculatorBody } from '@/components/calculators/CalculatorDetail';
import { getConfig } from '@/components/calculators/registry';
import { DISCLAIMER_CALC } from '@/components/calculators/data';

export function CalculatorEmbed({ slug }: { slug: string }) {
  const config = getConfig(slug);
  if (!config) return <EmptyState title="This calculator is not available" />;
  return (
    <div className="rounded-lg border border-line bg-surface p-3">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <span className="text-h3 font-medium text-ink">{config.name}</span>
        <Link
          href={`/calculators/${slug}`}
          className="rounded text-small font-medium text-royal underline underline-offset-2 hover:text-royal/80 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-royal/40"
        >
          Open the full calculator
        </Link>
      </div>
      <CalculatorBody config={config} />
      <p className="mt-3 text-caption text-ink-faint">{DISCLAIMER_CALC}</p>
    </div>
  );
}
