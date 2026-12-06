'use client';

import * as React from 'react';
import { HelpTip } from '@/components/ui/HelpTip';
import { EmptyState } from '@/components/ui/EmptyState';
import { cn } from '@/lib/cn';
import type { DataTableEmbed } from '@/features/articles/types';

export function DataTable({ embed }: { embed: DataTableEmbed }) {
  const [sort, setSort] = React.useState<{ key: string; dir: 'asc' | 'desc' } | null>(null);

  const rows = React.useMemo(() => {
    if (!sort) return embed.rows;
    const col = embed.columns.find((c) => c.key === sort.key);
    const sign = sort.dir === 'asc' ? 1 : -1;
    return [...embed.rows].sort((a, b) => {
      const x = a[sort.key];
      const y = b[sort.key];
      if (col?.numeric) return (Number(x) - Number(y)) * sign;
      return String(x ?? '').localeCompare(String(y ?? '')) * sign;
    });
  }, [embed.rows, embed.columns, sort]);

  const toggle = (key: string) =>
    setSort((s) => (s && s.key === key && s.dir === 'asc' ? { key, dir: 'desc' } : { key, dir: 'asc' }));

  return (
    <div className="w-full min-w-0 rounded-lg border border-line bg-surface p-3">
      <p className="text-small font-semibold text-ink">{embed.title}</p>
      {embed.rows.length === 0 ? (
        <EmptyState title="No rows to show" />
      ) : (
        <div className="mt-2 overflow-x-auto">
          <table className="w-full border-collapse text-small">
            <thead>
              <tr className="border-b border-line-strong text-left text-ink-muted">
                {embed.columns.map((c, i) => {
                  const active = sort?.key === c.key;
                  return (
                    <th
                      key={c.key}
                      scope="col"
                      aria-sort={active ? (sort.dir === 'asc' ? 'ascending' : 'descending') : 'none'}
                      className={cn(
                        'bg-surface-2 px-3 py-2.5 font-mono text-caption font-semibold uppercase tracking-[0.06em]',
                        c.numeric && 'text-right',
                        i === 0 && 'sticky left-0 z-10',
                      )}
                    >
                      <span className={cn('inline-flex items-center gap-1.5', c.numeric && 'flex-row-reverse')}>
                        <button
                          type="button"
                          onClick={() => toggle(c.key)}
                          className="rounded uppercase focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-royal/40"
                        >
                          {c.label}
                          <span aria-hidden="true" className="ml-1">
                            {active ? (sort.dir === 'asc' ? '▲' : '▼') : ''}
                          </span>
                        </button>
                        {c.tip && <HelpTip tip={c.tip} />}
                      </span>
                    </th>
                  );
                })}
              </tr>
            </thead>
            <tbody>
              {rows.map((r, ri) => (
                <tr key={ri} className="border-b border-line last:border-0">
                  {embed.columns.map((c, i) => (
                    <td
                      key={c.key}
                      className={cn(
                        'whitespace-nowrap px-3 py-2.5 tabular-nums text-ink',
                        c.numeric && 'text-right font-mono',
                        i === 0 && 'sticky left-0 bg-surface',
                      )}
                    >
                      {r[c.key] ?? ''}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <p className="mt-2 text-caption text-ink-muted">
        Source: {embed.source} · {embed.asOf}
      </p>
    </div>
  );
}
