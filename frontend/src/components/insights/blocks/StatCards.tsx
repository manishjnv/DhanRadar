import { HelpTip } from '@/components/ui/HelpTip';
import { cn } from '@/lib/cn';
import type { StatCardsEmbed } from '@/features/articles/types';

export function StatCards({ embed }: { embed: StatCardsEmbed }) {
  return (
    <div className="w-full min-w-0">
      <div
        className={cn(
          'grid gap-3',
          embed.cards.length === 3 ? 'grid-cols-1 sm:grid-cols-3' : 'grid-cols-2 lg:grid-cols-4',
        )}
      >
        {embed.cards.map((c) => (
          <div key={c.label} className="min-w-0 rounded-lg border border-line bg-surface p-3">
            <div className="flex items-center gap-1.5 text-caption uppercase text-ink-muted">
              <span>{c.label}</span>
              {c.tip && <HelpTip tip={c.tip} />}
            </div>
            <div className="mt-1 font-mono text-h3 font-semibold text-ink tabular-nums">{c.value}</div>
            {c.note && <div className="mt-0.5 text-small text-ink-secondary">{c.note}</div>}
          </div>
        ))}
      </div>
      <p className="mt-2 text-caption text-ink-muted">
        Source: {embed.source} · {embed.asOf}
      </p>
    </div>
  );
}
