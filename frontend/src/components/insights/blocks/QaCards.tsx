import type { QaCardsEmbed } from '@/features/articles/types';

export function QaCards({ embed }: { embed: QaCardsEmbed }) {
  return (
    <div className="grid w-full min-w-0 gap-3 md:grid-cols-2">
      {embed.items.map((it, i) => (
        <div
          key={it.q}
          className={`rounded-lg border border-line bg-surface p-3 ${embed.items.length % 2 && i === embed.items.length - 1 ? 'md:col-span-2' : ''}`}
        >
          <h3 className="text-small font-semibold text-ink">{it.q}</h3>
          <p className="mt-1 text-small text-ink-secondary">{it.a}</p>
        </div>
      ))}
    </div>
  );
}
