import { cn } from '@/lib/cn';
import type { CalloutEmbed } from '@/features/articles/types';

const TONES = {
  takeaway: { label: 'Key point', border: 'border-l-royal' },
  limits: { label: 'Keep in mind', border: 'border-l-amber' },
  example: { label: 'Worked example', border: 'border-l-cyan' },
  definition: { label: 'Definition', border: 'border-l-emerald' },
} as const;

export function Callout({ embed }: { embed: CalloutEmbed }) {
  const t = TONES[embed.tone];
  return (
    <aside
      role="note"
      className={cn('w-full min-w-0 rounded-lg border border-line border-l-2 bg-surface p-3', t.border)}
    >
      <p className="text-caption font-semibold uppercase tracking-[0.06em] text-ink-muted">{t.label}</p>
      <p className="mt-0.5 text-small font-semibold text-ink">{embed.title}</p>
      <p
        // Template string, not cn(): the class merger drops text-small next to a text colour.
        className={`mt-1 whitespace-pre-line text-small text-ink-secondary ${
          embed.tone === 'definition' && embed.body.split(/\n/).length >= 6 ? 'lg:columns-2 lg:gap-8' : ''
        }`}
      >
        {embed.body}
      </p>
    </aside>
  );
}
