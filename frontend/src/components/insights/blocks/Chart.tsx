'use client';

import * as React from 'react';
import { EmptyState } from '@/components/ui/EmptyState';
import { cn } from '@/lib/cn';
import { useWidth } from './useWidth';
import type { ChartEmbed } from '@/features/articles/types';

// Brand colours by token class, never by colour code.
const STROKE = ['stroke-royal', 'stroke-emerald', 'stroke-amber', 'stroke-cyan'] as const;
const FILL = ['fill-royal', 'fill-emerald', 'fill-amber', 'fill-cyan'] as const;
const BG = ['bg-royal', 'bg-emerald', 'bg-amber', 'bg-cyan'] as const;
const DASH = ['', '6 4', '2 3', '8 3 2 3'] as const;

const H = 300;
const M = { l: 52, r: 12, t: 10, b: 44 };

/** Round a positive maximum up to 1, 2, 2.5, 5 or 10 times a power of ten. */
export function niceMax(v: number): number {
  if (!(v > 0)) return 1;
  const mag = 10 ** Math.floor(Math.log10(v));
  const n = v / mag;
  const step = n <= 1 ? 1 : n <= 2 ? 2 : n <= 2.5 ? 2.5 : n <= 5 ? 5 : 10;
  return step * mag;
}

export function formatValue(v: number, unit?: string): string {
  return `${v.toLocaleString('en-IN', { maximumFractionDigits: 2 })}${unit ?? ''}`;
}

export function Chart({ embed }: { embed: ChartEmbed }) {
  const [asTable, setAsTable] = React.useState(false);
  const [active, setActive] = React.useState<number | null>(null);
  const [ref, W] = useWidth();
  const { x, series, kind, unit } = embed;

  if (x.length === 0 || series.length === 0) {
    return (
      <div className="w-full min-w-0 rounded-lg border border-line bg-surface p-3">
        <EmptyState title="No data for this chart" />
      </div>
    );
  }

  const all = series.flatMap((s) => s.values);
  const yMax = niceMax(Math.max(...all, 0));
  const rawMin = Math.min(...all, 0);
  const yMin = rawMin < 0 ? -niceMax(-rawMin) : 0;
  const pw = W - M.l - M.r;
  const ph = H - M.t - M.b;
  const sy = (v: number) => M.t + ph - ((v - yMin) / (yMax - yMin)) * ph;
  const colW = pw / x.length;
  const cx = (i: number) => M.l + colW * (i + 0.5);
  const ticks = [0, 1, 2, 3, 4].map((i) => yMin + ((yMax - yMin) * i) / 4);
  const every = Math.max(1, Math.ceil(x.length / (pw / 60)));
  const barW = Math.min(36, (colW * 0.7) / series.length);

  const clear = () => setActive(null);

  return (
    <div className="w-full min-w-0 rounded-lg border border-line bg-surface p-3">
      <div className="flex items-center justify-between gap-3">
        <p className="text-small font-semibold text-ink">{embed.title}</p>
        <button
          type="button"
          onClick={() => setAsTable((v) => !v)}
          className="shrink-0 rounded-md border border-line px-2 py-1 text-caption text-ink-secondary hover:bg-surface-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-royal/40"
        >
          {asTable ? 'Show as chart' : 'Show as table'}
        </button>
      </div>

      <ul className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-caption text-ink-secondary">
        {series.map((s, i) => (
          <li key={s.label} className="inline-flex items-center gap-1.5">
            <svg width="22" height="8" aria-hidden="true">
              <line
                x1="0"
                y1="4"
                x2="22"
                y2="4"
                className={STROKE[i % 4]}
                strokeWidth="3"
                strokeDasharray={DASH[i % 4]}
              />
            </svg>
            {s.label}
          </li>
        ))}
      </ul>

      {asTable ? (
        <div className="mt-2 overflow-x-auto">
          <table className="w-full border-collapse text-small">
            <thead>
              <tr className="border-b border-line-strong text-left">
                <th
                  scope="col"
                  className="sticky left-0 bg-surface-2 px-3 py-2.5 font-mono text-caption font-semibold uppercase text-ink-muted"
                >
                  {embed.xLabel}
                </th>
                {series.map((s) => (
                  <th
                    key={s.label}
                    scope="col"
                    className="bg-surface-2 px-3 py-2.5 text-right font-mono text-caption font-semibold uppercase text-ink-muted"
                  >
                    {s.label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {x.map((label, i) => (
                <tr key={`${label}-${i}`} className="border-b border-line last:border-0">
                  <td className="sticky left-0 whitespace-nowrap bg-surface px-3 py-2.5 text-ink">{label}</td>
                  {series.map((s) => (
                    <td key={s.label} className="whitespace-nowrap px-3 py-2.5 text-right font-mono tabular-nums text-ink">
                      {formatValue(s.values[i] ?? 0, unit)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <div
          ref={ref}
          role="presentation"
          className="relative mt-2"
          onMouseLeave={clear}
          onKeyDown={(e) => {
            if (e.key === 'Escape') clear();
          }}
        >
          <svg
            viewBox={`0 0 ${W} ${H}`}
            width="100%"
            role="img"
            aria-label={embed.title}
            className="block h-auto text-ink-muted"
          >
            {ticks.map((t) => (
              <g key={t}>
                <line x1={M.l} x2={W - M.r} y1={sy(t)} y2={sy(t)} stroke="var(--border)" strokeWidth="1" />
                <text x={M.l - 8} y={sy(t) + 4} textAnchor="end" fontSize="12" fill="currentColor" className="font-mono">
                  {formatValue(t)}
                </text>
              </g>
            ))}
            {x.map((label, i) =>
              i % every === 0 ? (
                <text key={`${label}-${i}`} x={cx(i)} y={H - M.b + 16} textAnchor="middle" fontSize="12" fill="currentColor" className="font-mono">
                  {label}
                </text>
              ) : null,
            )}
            <text x={M.l + pw / 2} y={H - 5} textAnchor="middle" fontSize="12" fill="currentColor">
              {embed.xLabel}
            </text>
            <text
              transform={`translate(11 ${M.t + ph / 2}) rotate(-90)`}
              textAnchor="middle"
              fontSize="12"
              fill="currentColor"
            >
              {embed.yLabel}
            </text>

            {active !== null && (
              <line x1={cx(active)} x2={cx(active)} y1={M.t} y2={M.t + ph} stroke="currentColor" strokeWidth="1" strokeDasharray="3 3" />
            )}

            {kind === 'line'
              ? series.map((s, si) => (
                  <g key={s.label} className={`${STROKE[si % 4]} ${FILL[si % 4]}`}>
                    <polyline
                      points={s.values.map((v, i) => `${cx(i)},${sy(v)}`).join(' ')}
                      fill="none"
                      strokeWidth="2"
                      strokeDasharray={DASH[si % 4]}
                    />
                    {s.values.map((v, i) => (
                      <circle key={i} cx={cx(i)} cy={sy(v)} r="3" stroke="none" />
                    ))}
                  </g>
                ))
              : series.map((s, si) =>
                  s.values.map((v, i) => {
                    const x0 = cx(i) - (barW * series.length) / 2 + si * barW;
                    const y0 = sy(Math.max(v, 0));
                    return (
                      <rect
                        key={`${si}-${i}`}
                        x={x0}
                        y={y0}
                        width={Math.max(barW - 2, 1)}
                        height={Math.abs(sy(v) - sy(0))}
                        className={FILL[si % 4]}
                      />
                    );
                  }),
                )}

            {x.map((label, i) => (
              <rect
                key={`hit-${label}-${i}`}
                x={M.l + colW * i}
                y={M.t}
                width={colW}
                height={ph}
                fill="transparent"
                tabIndex={0}
                role="button"
                aria-label={`${label}: ${series.map((s) => `${s.label} ${formatValue(s.values[i] ?? 0, unit)}`).join(', ')}`}
                className="outline-none focus-visible:outline focus-visible:outline-2 focus-visible:outline-royal"
                onMouseEnter={() => setActive(i)}
                onFocus={() => setActive(i)}
                onClick={() => setActive(i)}
                onBlur={clear}
              />
            ))}
          </svg>

          {active !== null && (
            <div
              role="status"
              className={cn(
                'pointer-events-none absolute top-2 z-10 -translate-x-1/2 rounded-lg border border-line bg-surface px-2.5 py-1.5 text-caption text-ink',
              )}
              style={{ left: `${Math.min(Math.max((cx(active) / W) * 100, 15), 85)}%` }}
            >
              <div className="font-semibold">{x[active]}</div>
              {series.map((s, si) => (
                <div key={s.label} className="flex items-center gap-1.5 whitespace-nowrap">
                  <span aria-hidden="true" className={`inline-block h-2 w-2 rounded-full ${BG[si % 4]}`} />
                  <span className="text-ink-secondary">{s.label}</span>
                  <span className="ml-auto pl-2 font-mono font-semibold tabular-nums">
                    {formatValue(s.values[active] ?? 0, unit)}
                  </span>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      <p className="mt-2 text-caption text-ink-muted">
        Source: {embed.source} · {embed.asOf}
      </p>
    </div>
  );
}
