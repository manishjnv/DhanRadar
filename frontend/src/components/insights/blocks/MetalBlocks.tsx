'use client';

/**
 * Gold and silver explorer blocks for the Insights article.
 *
 * Every number comes from ONE static file made by `analysis/gold_article.py`
 * (World Bank monthly averages + FRED). No network call. The Gold/Silver and ₹/US$
 * choice is shared by all blocks on the page through a tiny module store (no provider,
 * so blocks can sit anywhere in the server-rendered article). With JavaScript off the
 * server HTML shows the default view: gold in rupees.
 *
 * Compliance: public prices and plain arithmetic. History only, never a forecast.
 * Colour is never the only cue: each value carries a sign, an arrow or a text label.
 */

import * as React from 'react';
import { cn } from '@/lib/cn';
import type { MetalEmbed } from '@/features/articles/types';
import data from '@/content/insights/gold-silver-50-years.data.json';

type Metal = 'gold' | 'silver';
type Cur = 'inr' | 'usd';
type Key = `${Metal}_${Cur}`;
type Choice = { metal: Metal; cur: Cur };

// ---- shared choice (module store) -------------------------------------------------
const SERVER: Choice = { metal: 'gold', cur: 'inr' };
let choice: Choice = SERVER;
const listeners = new Set<() => void>();
const subscribe = (fn: () => void) => {
  listeners.add(fn);
  return () => void listeners.delete(fn);
};
function setChoice(next: Partial<Choice>) {
  choice = { ...choice, ...next };
  listeners.forEach((fn) => fn());
}
function useChoice() {
  const c = React.useSyncExternalStore(subscribe, () => choice, () => SERVER);
  const key = `${c.metal}_${c.cur}` as Key;
  return { ...c, key, d: data.metals[key] };
}

// ---- formatting -------------------------------------------------------------------
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const FULL: Record<string, string> = {
  Jan: 'January', Feb: 'February', Mar: 'March', Apr: 'April', May: 'May', Jun: 'June',
  Jul: 'July', Aug: 'August', Sep: 'September', Oct: 'October', Nov: 'November', Dec: 'December',
};
/** "2026-11" -> "Nov 2026" */
export const ym = (s: string) => `${MONTHS[Number(s.slice(5, 7)) - 1]} ${s.slice(0, 4)}`;
/** +12.3% with an arrow, so the direction does not depend on colour. */
export function pct(x: number, digits = 1): string {
  const v = (x * 100).toFixed(digits);
  return `${x > 0 ? '▲ +' : x < 0 ? '▼ ' : ''}${v.replace('-', '−')}%`;
}
const plainPct = (x: number, digits = 0) => `${(x * 100).toFixed(digits).replace('-', '−')}%`;
export function money(v: number, cur: Cur): string {
  if (cur === 'usd') return `US$${v.toLocaleString('en-US', { maximumFractionDigits: v < 100 ? 2 : 0 })}`;
  if (v >= 1e7) return `₹${(v / 1e7).toFixed(2)} crore`;
  if (v >= 1e5) return `₹${(v / 1e5).toFixed(2)} lakh`;
  return `₹${Math.round(v).toLocaleString('en-IN')}`;
}
const tone = (x: number) => (x > 0 ? 'text-royal' : x < 0 ? 'text-amber' : 'text-ink');
const LAST = ym(data.last_month);
const NAMES: Record<Metal, string> = { gold: 'Gold', silver: 'Silver' };
const unitOf = (k: Key) =>
  ({ gold_inr: '₹ per 10 g', silver_inr: '₹ per kg', gold_usd: 'US$ per ounce', silver_usd: 'US$ per ounce' })[k];

// ---- small shared parts -----------------------------------------------------------
function Seg<T extends string>({
  label, value, options, onChange,
}: { label: string; value: T; options: readonly { v: T; t: string }[]; onChange: (v: T) => void }) {
  return (
    <div role="group" aria-label={label} className="inline-flex overflow-hidden rounded-md border border-line">
      {options.map((o) => (
        <button
          key={o.v}
          type="button"
          aria-pressed={value === o.v}
          onClick={() => onChange(o.v)}
          className={cn(
            'min-h-[36px] px-3 text-small font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-royal/50',
            value === o.v ? 'bg-royal text-white' : 'bg-surface text-ink-secondary hover:bg-surface-2',
          )}
        >
          {value === o.v ? '✓ ' : ''}
          {o.t}
        </button>
      ))}
    </div>
  );
}

function Switches() {
  const { metal, cur } = useChoice();
  return (
    <div className="flex flex-wrap gap-2">
      <Seg label="Metal" value={metal} onChange={(v) => setChoice({ metal: v })}
        options={[{ v: 'gold', t: 'Gold' }, { v: 'silver', t: 'Silver' }]} />
      <Seg label="Currency" value={cur} onChange={(v) => setChoice({ cur: v })}
        options={[{ v: 'inr', t: 'Rupees (₹)' }, { v: 'usd', t: 'US dollars' }]} />
    </div>
  );
}

/** Real pixel width of a chart box, so chart text keeps one size on every screen. */
function useWidth(initial = 720) {
  const ref = React.useRef<HTMLDivElement>(null);
  const [w, setW] = React.useState(initial);
  React.useEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(() => el.clientWidth > 0 && setW(el.clientWidth));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, w] as const;
}

function Card({ title, children, side, table }: {
  title: string; children: React.ReactNode; side?: React.ReactNode; table?: React.ReactNode;
}) {
  return (
    <figure className="w-full min-w-0 rounded-lg border border-line bg-surface p-3">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <figcaption className="text-small font-semibold text-ink">{title}</figcaption>
        <Switches />
      </div>
      {side ? (
        <div className="mt-3 grid grid-cols-1 gap-4 lg:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
          <div className="min-w-0">{children}</div>
          <div className="min-w-0 space-y-2">{side}</div>
        </div>
      ) : (
        <div className="mt-3">{children}</div>
      )}
      {table && (
        <details className="mt-3">
          <summary className="cursor-pointer text-caption text-royal underline underline-offset-2">Show as table</summary>
          <div className="mt-2 overflow-x-auto">{table}</div>
        </details>
      )}
      <p className="mt-2 text-caption text-ink-muted">
        Source: {data.source_line} · monthly averages to {LAST}
      </p>
    </figure>
  );
}

function Table({ head, rows }: { head: readonly string[]; rows: readonly (readonly (string | number)[])[] }) {
  return (
    <table className="w-full border-collapse text-small">
      <thead>
        <tr className="border-b border-line-strong text-left">
          {head.map((h, i) => (
            <th key={h} scope="col" className={cn('px-2 py-1.5 font-mono text-caption uppercase text-ink-muted', i > 0 && 'text-right')}>
              {h}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {rows.map((r, i) => (
          <tr key={i} className="border-b border-line last:border-0">
            {r.map((c, j) => (
              <td key={j} className={cn('whitespace-nowrap px-2 py-1.5 text-ink', j > 0 && 'text-right font-mono tabular-nums')}>
                {c}
              </td>
            ))}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function Stat({ label, value, note, cls }: { label: string; value: string; note?: string; cls?: string }) {
  return (
    <div className="min-w-0 rounded-lg border border-line bg-surface p-3">
      <div className="text-caption uppercase text-ink-muted">{label}</div>
      <div className={cn('mt-0.5 font-mono text-h3 font-semibold tabular-nums text-ink', cls)}>{value}</div>
      {note && <div className="mt-0.5 text-caption text-ink-secondary">{note}</div>}
    </div>
  );
}

// ---- 1. switch --------------------------------------------------------------------
function SwitchView() {
  const { metal, cur, key } = useChoice();
  return (
    <div className="rounded-lg border border-line bg-surface p-3">
      <p className="text-small font-semibold text-ink">Choose what the charts on this page show</p>
      <div className="mt-2">
        <Switches />
      </div>
      <p className="mt-2 text-caption text-ink-secondary" role="status">
        Showing: {NAMES[metal]} in {cur === 'inr' ? 'rupees' : 'US dollars'} ({unitOf(key)}). Every chart below
        changes with this choice.
      </p>
    </div>
  );
}

// ---- price history (log scale) ---------------------------------------------------
const axisMoney = (v: number, cur: Cur) =>
  cur === 'usd' ? `$${v.toLocaleString('en-US')}` : v >= 1e5 ? `₹${v / 1e5} lakh` : `₹${v.toLocaleString('en-IN')}`;

function PriceView() {
  const { metal, cur, key, d } = useChoice();
  const p = d.series.price;
  const start = Number(d.series.start.slice(0, 4));
  const [ref, W] = useWidth();
  const H = 300, L = 62, R = 10, T = 22, B = 24;
  const lo = Math.log10(Math.min(...p)), hi = Math.log10(Math.max(...p));
  const x = (i: number) => L + ((W - L - R) * i) / (p.length - 1);
  const y = (v: number) => T + (H - T - B) * (1 - (Math.log10(v) - lo) / (hi - lo));
  const line = (vals: readonly number[], from = 0) =>
    vals.map((v, i) => `${i ? 'L' : 'M'}${x(i + from).toFixed(1)},${y(v).toFixed(1)}`).join(' ');
  // ponytail: 12-month average recomputed here (623 points), not stored in the data file
  const avg = p.slice(11).map((_, i) => p.slice(i, i + 12).reduce((a, b) => a + b, 0) / 12);
  const ticks: number[] = [];
  for (let e = Math.floor(lo); e <= Math.ceil(hi); e++)
    for (const m of [1, 2, 5]) {
      const v = m * 10 ** e;
      if (Math.log10(v) >= lo && Math.log10(v) <= hi) ticks.push(v);
    }
  const top = p.indexOf(Math.max(...p));
  const last = p.length - 1;
  const mult = d.long_run[0].multiple;
  const fiveYears = Array.from({ length: Math.floor(last / 60) + 1 }, (_, i) => i * 60);
  return (
    <Card
      title={`${NAMES[metal]} in ${cur === 'inr' ? 'rupees' : 'US dollars'}, 1975 to ${LAST}: about ${Math.round(mult)} times higher, with long flat and falling stretches`}
      table={
        <Table
          head={['Month', `Price (${unitOf(key)})`]}
          rows={[...fiveYears.map((i) => [`Jan ${start + i / 12}`, money(p[i], cur)]), [LAST, money(p[last], cur)]]}
        />
      }
    >
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
            <Stat label="January 1975" value={money(p[0], cur)} />
            <Stat label={`Highest, ${ym(d.now.all_time_high.month)}`} value={money(d.now.all_time_high.price, cur)} />
            <div className="col-span-2 sm:col-span-1">
              <Stat label={LAST} value={money(p[last], cur)} note={`${plainPct(d.now.all_time_high.distance)} from the highest`} />
            </div>
          </div>
      <p className="my-2 text-small text-ink-secondary" role="status">
        Showing {NAMES[metal].toLowerCase()} in {cur === 'inr' ? 'rupees' : 'US dollars'} ({unitOf(key)}). The buttons
        above change every chart on this page. Each line on the left of the chart is about double the line below it,
        so the same % change looks the same size in every decade.
      </p>
      <p className="mb-1 flex flex-wrap gap-x-4 text-caption text-ink-muted" aria-hidden="true">
        <span><span className="mr-1 inline-block w-5 border-t-2 border-royal align-middle" />Price</span>
        <span><span className="mr-1 inline-block w-5 border-t-2 border-dashed border-ink-muted align-middle" />12-month average</span>
        <span><span className="mr-1 inline-block h-2 w-2 rounded-full bg-amber align-middle" />Highest month</span>
      </p>
      <div ref={ref}>
      <svg viewBox={`0 0 ${W} ${H}`} width="100%" role="img" className="block h-auto text-ink-muted"
        aria-label={`${NAMES[metal]} monthly average price from January 1975 to ${LAST}, ${unitOf(key)}. It rose from ${money(p[0], cur)} to ${money(p[last], cur)}. The highest month was ${ym(d.now.all_time_high.month)} at ${money(d.now.all_time_high.price, cur)}.`}>
        {ticks.map((t) => (
          <g key={t}>
            <line x1={L} x2={W - R} y1={y(t)} y2={y(t)} stroke="var(--border)" strokeWidth="1" />
            <text x={L - 6} y={y(t) + 4} textAnchor="end" fontSize="12" fill="currentColor" className="font-mono">{axisMoney(t, cur)}</text>
          </g>
        ))}
        {[1980, 1990, 2000, 2010, 2020].map((yr) => (
          <text key={yr} x={x((yr - start) * 12)} y={H - 8} textAnchor="middle" fontSize="12" fill="currentColor" className="font-mono">{yr}</text>
        ))}
        <path d={`${line(p)} L${x(last)},${H - B} L${x(0)},${H - B} Z`} fill="#1E5EFF" fillOpacity="0.07" />
        <path d={line(avg, 11)} fill="none" stroke="currentColor" strokeWidth="1.5" strokeDasharray="5 4" />
        <path d={line(p)} fill="none" stroke="#1E5EFF" strokeWidth="2" strokeLinejoin="round" />
        <circle cx={x(top)} cy={y(p[top])} r="4.5" fill="#F5A623" stroke="#fff" strokeWidth="1.5" />
        <text x={x(top) - 8} y={y(p[top]) - 6} textAnchor="end" fontSize="12" fill="currentColor">{ym(d.now.all_time_high.month)}</text>
        <circle cx={x(last)} cy={y(p[last])} r="4" fill="#1E5EFF" stroke="#fff" strokeWidth="1.5" />
      </svg>
      </div>
    </Card>
  );
}

// ---- growth by decade ---------------------------------------------------------
/** Average growth per year from January of each decade to January of the next (last one: to the last month). */
export function decades(prices: readonly number[], startYear: number) {
  const out: { label: string; perYear: number }[] = [];
  const last = prices.length - 1;
  for (let y0 = startYear; (y0 - startYear) * 12 < last; y0 = Math.floor(y0 / 10) * 10 + 10) {
    const i0 = (y0 - startYear) * 12;
    const i1 = Math.min((Math.floor(y0 / 10) * 10 + 10 - startYear) * 12, last);
    out.push({
      label: i1 === last ? `${y0} to now` : y0 % 10 ? `${y0}–${String(y0 + 4).slice(2)}` : `${y0}s`,
      perYear: (prices[i1] / prices[i0]) ** (12 / (i1 - i0)) - 1,
    });
  }
  return out;
}

function DecadesView() {
  const { metal, d } = useChoice();
  const rows = decades(d.series.price, Number(d.series.start.slice(0, 4)));
  const best = rows.reduce((a, b) => (b.perYear > a.perYear ? b : a));
  const worst = rows.reduce((a, b) => (b.perYear < a.perYear ? b : a));
  const [ref, W] = useWidth();
  const H = 230, L = 4, R = 4, T = 24, B = 26;
  const max = Math.max(...rows.map((r) => r.perYear), 0.01), min = Math.min(...rows.map((r) => r.perYear), 0);
  const y = (v: number) => T + ((H - T - B - (min < 0 ? 18 : 0)) * (max - v)) / (max - min);
  const bw = (W - L - R) / rows.length;
  return (
    <Card
      title={`${NAMES[metal]}, growth per year in each decade: from ${pct(worst.perYear)} (${worst.label}) to ${pct(best.perYear)} (${best.label})`}
      table={<Table head={['Period', 'Average growth per year']} rows={rows.map((r) => [r.label, pct(r.perYear)])} />}
      side={
        <>
          <div className="grid grid-cols-2 gap-2">
            <Stat label={`Strongest: ${best.label}`} value={pct(best.perYear)} cls={tone(best.perYear)} note="a year" />
            <Stat label={`Weakest: ${worst.label}`} value={pct(worst.perYear)} cls={tone(worst.perYear)} note="a year" />
          </div>
          <p className="text-small text-ink-secondary">
            Each bar is the steady yearly rate from January of the first year to January ten years later. The last bar
            ends in {LAST}. A person who held for only one decade could get a very different result from the 50-year
            average.
          </p>
        </>
      }
    >
      <div ref={ref}>
      <svg viewBox={`0 0 ${W} ${H}`} width="100%" role="img" className="block h-auto text-ink-muted"
        aria-label={`Average growth per year of ${NAMES[metal]} in each decade. ${rows.map((r) => `${r.label}: ${pct(r.perYear)}`).join('. ')}.`}>
        {rows.map((r, i) => {
          const up = r.perYear >= 0;
          const top = up ? y(r.perYear) : y(0);
          const h = Math.max(Math.abs(y(r.perYear) - y(0)), 2);
          return (
            <g key={r.label}>
              <rect x={L + i * bw + bw * 0.14} y={top} width={bw * 0.72} height={h} rx="3" fill={up ? '#1E5EFF' : '#F5A623'} fillOpacity={up ? 0.85 : 1} />
              <text x={L + i * bw + bw / 2} y={up ? top - 6 : top + h + 14} textAnchor="middle" fontSize="12" fontWeight="600" className="font-mono fill-ink">
                {W < 480 ? plainPct(r.perYear, 1) : pct(r.perYear)}
              </text>
              <text x={L + i * bw + bw / 2} y={H - 8} textAnchor="middle" fontSize="12" fill="currentColor">{W < 480 ? r.label.replace(' to now', '+') : r.label}</text>
            </g>
          );
        })}
        <line x1={L} x2={W - R} y1={y(0)} y2={y(0)} stroke="currentColor" strokeWidth="1" />
      </svg>
      </div>
    </Card>
  );
}

// ---- year by month heatmap ----------------------------------------------------
function HeatmapView() {
  const { metal, d } = useChoice();
  const grid = d.month_pattern.heatmap;
  const [sel, setSel] = React.useState<{ y: number; m: number } | null>(null);
  const cell = sel ? grid.find((r) => r.year === sel.y)?.changes[sel.m] : undefined;
  const all = grid.flatMap((r) => r.changes).filter((c): c is number => c !== null && c !== undefined);
  const up = all.filter((c) => c > 0).length;
  return (
    <Card
      title={`${NAMES[metal]}: every month since 1975. The price rose in ${up} of ${all.length} months (${plainPct(up / all.length)}); no column is one colour`}
      table={
        <Table
          head={['Year', ...MONTHS]}
          rows={grid.map((r) => [r.year, ...MONTHS.map((_, i) => (r.changes[i] == null ? '—' : plainPct(r.changes[i] as number, 1)))])}
        />
      }
      side={
        <>
      <p className="flex flex-col gap-1 text-caption text-ink-muted">
        <span><span className="mr-1 inline-block h-2.5 w-4 rounded-[1px] bg-royal align-middle" />▲ Blue: the price rose</span>
        <span><span className="mr-1 inline-block h-2.5 w-4 rounded-[1px] bg-amber align-middle" />▼ Orange: the price fell</span>
        <span>Stronger colour: bigger change (full colour at 8% or more).</span>
      </p>
      <p className="min-h-[3em] rounded-lg border border-line bg-surface-2 p-2 text-small text-ink-secondary" aria-live="polite">
        {sel && cell != null ? (
          <><span className="font-semibold text-ink">{FULL[MONTHS[sel.m]]} {sel.y}:</span> {pct(cell)}</>
        ) : (
          'Point at or tap a square to see that month. Each row is a year, each column a month.'
        )}
      </p>
          <p className="text-small text-ink-secondary">
            Read down one column. A month that was reliably good would be blue from top to bottom. Every column has both
            colours.
          </p>
        </>
      }
    >
      <div className="grid grid-cols-[2.6rem_repeat(12,minmax(0,1fr))] gap-px" aria-hidden="true" onMouseLeave={() => setSel(null)}>
        <span />
        {MONTHS.map((m) => (
          <span key={m} className="text-center text-caption text-ink-muted">{m.slice(0, 1)}<span className="hidden sm:inline">{m.slice(1)}</span></span>
        ))}
        {grid.map((r) => (
          <React.Fragment key={r.year}>
            <span className="pr-1 text-right font-mono text-[10px] leading-[10px] text-ink-muted">{r.year % 5 === 0 ? r.year : ''}</span>
            {MONTHS.map((_, i) => {
              const c = r.changes[i];
              if (c == null) return <span key={i} className="h-2.5" />;
              return (
                // Pointer-only extra: the grid is aria-hidden and "Show as table" is the keyboard and screen-reader route.
                // eslint-disable-next-line jsx-a11y/click-events-have-key-events, jsx-a11y/no-static-element-interactions
                <span
                  key={i}
                  onMouseEnter={() => setSel({ y: r.year, m: i })}
                  onClick={() => setSel({ y: r.year, m: i })}
                  className={cn('h-2.5 rounded-[1px]', c >= 0 ? 'bg-royal' : 'bg-amber',
                    sel?.y === r.year && sel.m === i && 'outline outline-2 outline-ink')}
                  style={{ opacity: Math.max(0.12, Math.min(1, Math.abs(c) / 0.08)) }}
                />
              );
            })}
          </React.Fragment>
        ))}
      </div>
    </Card>
  );
}

// ---- 2. now -----------------------------------------------------------------------
function NowView() {
  const { metal, cur, key, d } = useChoice();
  const n = d.now;
  return (
    <Card
      title={`${NAMES[metal]} in ${LAST}: ${money(n.price, cur)} (${unitOf(key)}), ${plainPct(n.all_time_high.distance)} from its highest month`}
      table={
        <Table
          head={['Measure', 'Value']}
          rows={[
            ['Average price in ' + LAST, money(n.price, cur)],
            ['Highest monthly average (' + ym(n.all_time_high.month) + ')', money(n.all_time_high.price, cur)],
            ['Change in 1 month', pct(n.change['1m'])],
            ['Change in 3 months', pct(n.change['3m'])],
            ['Change in 12 months', pct(n.change['12m'])],
            ['Change in 5 years', pct(n.change['5y'])],
          ]}
        />
      }
    >
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 xl:grid-cols-6">
        <Stat label={`Price, ${LAST}`} value={money(n.price, cur)} note={unitOf(key)} />
        <Stat label="From its highest month" value={pct(n.all_time_high.distance)} cls={tone(n.all_time_high.distance)}
          note={`Highest: ${ym(n.all_time_high.month)}`} />
        <Stat label="Last 12 months" value={pct(n.change['12m'])} cls={tone(n.change['12m'])}
          note={`3 months: ${pct(n.change['3m'])}`} />
        <Stat label="Last 5 years" value={pct(n.change['5y'])} cls={tone(n.change['5y'])} />
        <Stat label="Growth per year since 1975" value={pct(d.long_run[0].growth_per_year)} cls={tone(d.long_run[0].growth_per_year)}
          note={`${Math.round(d.long_run[0].multiple)} times in ${d.long_run[0].years} years`} />
        <Stat label="Deepest fall since 1975" value={pct(d.roughness.deepest_fall, 0)} cls={tone(d.roughness.deepest_fall)}
          note={`Rose in ${plainPct(d.roughness.share_of_years_up)} of calendar years`} />
      </div>
    </Card>
  );
}

// ---- 3. calculator ----------------------------------------------------------------
/** Value today of an amount put in at January of `year`, and the roughest patch on the way. */
export function grow(prices: readonly number[], startYear: number, year: number, amount: number) {
  const i0 = (year - startYear) * 12;
  const last = prices.length - 1;
  const mult = prices[last] / prices[i0];
  const years = (last - i0) / 12;
  let peak = i0;
  let worst = { depth: 0, peak: i0, bottom: i0 };
  for (let i = i0; i <= last; i++) {
    if (prices[i] > prices[peak]) peak = i;
    const dd = prices[i] / prices[peak] - 1;
    if (dd < worst.depth) worst = { depth: dd, peak, bottom: i };
  }
  let back = -1;
  for (let i = worst.bottom; i <= last; i++) {
    if (prices[i] >= prices[worst.peak]) {
      back = i;
      break;
    }
  }
  return {
    value: amount * mult,
    perYear: years > 0 ? mult ** (1 / years) - 1 : 0,
    years,
    worst,
    yearsToRecover: back >= 0 ? (back - worst.peak) / 12 : null,
  };
}

function CalculatorView() {
  const { metal, cur, d } = useChoice();
  const [amount, setAmount] = React.useState(10000);
  const [year, setYear] = React.useState(2005);
  const id = React.useId();
  const start = Number(d.series.start.slice(0, 4));
  const lastYear = Number(data.last_month.slice(0, 4)) - 1;
  const g = grow(d.series.price, start, year, amount);
  const at = (i: number) => `${MONTHS[i % 12]} ${start + Math.floor(i / 12)}`;
  const sym = cur === 'inr' ? '₹' : 'US$';
  return (
    <Card title={`What ${money(amount, cur)} put into ${metal} in January ${year} became`}>
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <label htmlFor={`${id}a`} className="text-small text-ink-secondary">
          Amount ({sym})
          <input
            id={`${id}a`} type="number" inputMode="numeric" min={100} step={1000} value={amount}
            onChange={(e) => setAmount(Math.max(0, Number(e.target.value) || 0))}
            className="mt-1 block h-9 w-full rounded-md border border-line bg-surface px-2 font-mono text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-royal/40"
          />
        </label>
        <label htmlFor={`${id}y`} className="text-small text-ink-secondary">
          Start (January of the year)
          <select
            id={`${id}y`} value={year} onChange={(e) => setYear(Number(e.target.value))}
            className="mt-1 block h-9 w-full rounded-md border border-line bg-surface px-2 font-mono text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-royal/40"
          >
            {Array.from({ length: lastYear - start + 1 }, (_, i) => start + i).map((y) => (
              <option key={y} value={y}>{y}</option>
            ))}
          </select>
        </label>
      </div>
      <div className="mt-3 grid grid-cols-2 gap-3 lg:grid-cols-4" aria-live="polite">
        <Stat label={`Value in ${LAST}`} value={money(g.value, cur)} note={`${(g.value / (amount || 1)).toFixed(1)} times the amount`} />
        <Stat label="Average growth per year" value={plainPct(g.perYear, 1)} note={`over ${g.years.toFixed(1)} years`} />
        <Stat label="Deepest fall on the way" value={pct(g.worst.depth, 0)} cls={tone(g.worst.depth)}
          note={g.worst.depth < 0 ? `${at(g.worst.peak)} to ${at(g.worst.bottom)}` : 'No fall yet'} />
        <Stat label="Time to get back" value={g.worst.depth === 0 ? '—' : g.yearsToRecover === null ? 'Not yet' : `${g.yearsToRecover.toFixed(1)} years`}
          note={g.yearsToRecover === null && g.worst.depth < 0 ? 'Still below that peak' : 'from the peak to the same price'} />
      </div>
      <p className="mt-2 text-caption text-ink-secondary">
        This is the price change only. It leaves out tax, making charges, storage and fund costs. Past growth does not
        tell you future growth.
      </p>
    </Card>
  );
}

// ---- 4. below its peak ------------------------------------------------------------
function BelowPeakView() {
  const { metal, d } = useChoice();
  const s = d.series.below_peak;
  const start = Number(d.series.start.slice(0, 4));
  const [ref, W] = useWidth();
  const H = 250, L = 44, R = 8, T = 24, B = 24;
  const min = Math.min(...s);
  const floor = Math.floor(min * 10) / 10;
  const x = (i: number) => L + ((W - L - R) * i) / (s.length - 1);
  const y = (v: number) => T + ((H - T - B) * v) / floor;
  const path = `M${x(0)},${y(0)} ` + s.map((v, i) => `L${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(' ') + ` L${x(s.length - 1)},${y(0)} Z`;
  const done = d.falls.filter((f) => f.years_to_recover !== null);
  const longest = done.reduce((a, b) => ((b.years_to_recover ?? 0) > (a.years_to_recover ?? 0) ? b : a), done[0]);
  const idx = (m: string) => Math.max(0, (Number(m.slice(0, 4)) - start) * 12 + Number(m.slice(5, 7)) - 1);
  const open = d.falls.find((f) => f.recovered === null);
  const ticks = Array.from({ length: Math.round(-floor * 10 / 2) + 1 }, (_, i) => -i * 0.2).filter((t) => t >= floor);
  return (
    <Card
      title={`${NAMES[metal]}: how far the price was below its earlier peak. Deepest fall ${plainPct(d.roughness.deepest_fall)}; longest wait ${longest.years_to_recover} years`}
      table={
        <Table
          head={['Peak month', 'Lowest month', 'Fall', 'Back at the peak', 'Years to get back']}
          rows={d.falls.map((f) => [
            ym(f.peak), ym(f.bottom), plainPct(f.depth), f.recovered ? ym(f.recovered) : 'Not yet',
            f.years_to_recover ?? `${f.years_below_so_far} so far`,
          ])}
        />
      }
      side={
        <>
          <div className="grid grid-cols-2 gap-2">
            <Stat label="Deepest fall" value={pct(d.roughness.deepest_fall, 0)} cls={tone(d.roughness.deepest_fall)} />
            <Stat label="Longest wait" value={`${longest.years_to_recover} years`} note={`${ym(longest.peak)} to ${ym(longest.recovered ?? '')}`} />
          </div>
      <p className="text-small text-ink-secondary">
        0% means the price was at a new high. The shaded band is the longest wait: a buyer at the {ym(longest.peak)} peak
        saw the same price again only in {ym(longest.recovered ?? '')}.
        {open && ` The price is now ${plainPct(open.depth)} below its ${ym(open.peak)} peak.`}
      </p>
        </>
      }
    >
      <div ref={ref}>
      <svg viewBox={`0 0 ${W} ${H}`} width="100%" role="img" className="block h-auto text-ink-muted"
        aria-label={`${NAMES[metal]} price compared with its earlier peak, 1975 to ${LAST}. The deepest fall was ${plainPct(d.roughness.deepest_fall)}. The longest wait to get back was ${longest.years_to_recover} years, from ${ym(longest.peak)} to ${ym(longest.recovered ?? '')}.`}>
        <rect x={x(idx(longest.peak))} y={T} width={x(idx(longest.recovered ?? longest.peak)) - x(idx(longest.peak))} height={H - T - B}
          fill="currentColor" opacity="0.10" />
        {ticks.map((t) => (
          <g key={t}>
            <line x1={L} x2={W - R} y1={y(t)} y2={y(t)} stroke="var(--border)" strokeWidth="1" />
            <text x={L - 6} y={y(t) + 4} textAnchor="end" fontSize="12" fill="currentColor" className="font-mono">{plainPct(t)}</text>
          </g>
        ))}
        {[1980, 1990, 2000, 2010, 2020].map((yr) => (
          <text key={yr} x={x((yr - start) * 12)} y={H - 8} textAnchor="middle" fontSize="12" fill="currentColor" className="font-mono">{yr}</text>
        ))}
        <path d={path} fill="#F5A623" fillOpacity="0.35" stroke="#F5A623" strokeWidth="1.5" />
        <text x={(x(idx(longest.peak)) + x(idx(longest.recovered ?? longest.peak))) / 2} y={16} textAnchor="middle" fontSize="12" fill="currentColor">
          Longest wait: {longest.years_to_recover} years
        </text>
      </svg>
      </div>
    </Card>
  );
}

// ---- 5. months --------------------------------------------------------------------
const VERDICT = { 'often up': '▲ often up', mixed: '● mixed', 'often down': '▼ often down' } as const;
function MonthsView() {
  const { metal, d } = useChoice();
  const months = d.month_pattern.months;
  const top = months.reduce((a, b) => (b.share_up > a.share_up ? b : a), months[0]);
  const [sel, setSel] = React.useState<string | null>(null);
  const m = months.find((q) => q.month === sel) ?? top;
  const mixed = months.filter((q) => q.verdict === 'mixed').length;
  return (
    <Card
      title={`${NAMES[metal]}: ${mixed} of 12 months are mixed. ${FULL[top.month]} rose most often, in ${plainPct(top.share_up)} of years`}
      table={
        <Table
          head={['Month', 'Years it rose', 'Reading', 'Average change', 'Middle change', 'Best year', 'Worst year']}
          rows={months.map((q) => [
            FULL[q.month], plainPct(q.share_up), q.verdict, pct(q.mean), pct(q.median),
            `${q.best.year}: ${pct(q.best.change)}`, `${q.worst.year}: ${pct(q.worst.change)}`,
          ])}
        />
      }
    >
      <div className="relative flex h-40 items-end gap-1" role="group" aria-label="Share of years in which the price rose, for each month">
        <div className="pointer-events-none absolute inset-x-0 border-t border-dashed border-line-strong" style={{ bottom: '50%' }}>
        </div>
        {months.map((q) => (
          <button
            key={q.month} type="button" onClick={() => setSel(q.month)} aria-pressed={m.month === q.month}
            aria-label={`${FULL[q.month]}: rose in ${plainPct(q.share_up)} of years, ${q.verdict}`}
            className="group flex h-full min-w-0 flex-1 flex-col justify-end focus-visible:outline-none"
          >
            <span className="text-center font-mono text-caption tabular-nums text-ink">{Math.round(q.share_up * 100)}</span>
            <span
              className={cn(
                'block w-full rounded-t-sm group-focus-visible:ring-2 group-focus-visible:ring-royal/50',
                q.verdict === 'often up' ? 'bg-royal' : q.verdict === 'often down' ? 'bg-amber' : 'bg-ink-muted/40',
                m.month === q.month && 'outline outline-2 outline-ink',
              )}
              style={{ height: `${q.share_up * 100}%` }}
            />
          </button>
        ))}
      </div>
      <div className="mt-1 flex gap-1" aria-hidden="true">
        {months.map((q) => (
          <span key={q.month} className="min-w-0 flex-1 text-center text-caption text-ink-muted">
            {q.month}
            <br />
            {VERDICT[q.verdict as keyof typeof VERDICT].slice(0, 1)}
          </span>
        ))}
      </div>
      <p className="mt-1 text-caption text-ink-muted">▲ often up (60% of years or more) · ● mixed · ▼ often down (40% or fewer). Dashed line: 50%, a coin toss. Tap a bar.</p>
      <p className="mt-2 text-small text-ink-secondary" aria-live="polite">
        <span className="font-semibold text-ink">{FULL[m.month]}: {VERDICT[m.verdict as keyof typeof VERDICT]}.</span> The price rose in{' '}
        {plainPct(m.share_up)} of {m.n} years. Average change {pct(m.mean)}; middle change {pct(m.median)}. Best: {m.best.year} (
        {pct(m.best.change)}). Worst: {m.worst.year} ({pct(m.worst.change)}). The average was above zero in {m.decades_up} of{' '}
        {m.decades} decades.
      </p>
    </Card>
  );
}

// ---- 6. hindsight vs reality ------------------------------------------------------
function HindsightView() {
  const { metal, d } = useChoice();
  const [hold, setHold] = React.useState<'3m' | '6m' | '12m'>('6m');
  const h = d.hindsight_vs_reality[hold];
  const rows = [
    { t: `Best month chosen afterwards (${FULL[h.hindsight.month]})`, v: h.hindsight, tag: 'Hindsight' },
    { t: 'Month chosen each year from earlier years only', v: h.reality, tag: 'Realistic' },
    { t: 'Any month, no timing', v: h.any_month, tag: 'No timing' },
  ];
  const max = Math.max(...rows.map((q) => Math.abs(q.v.median)), 0.001);
  return (
    <Card
      title={`${NAMES[metal]}: hindsight showed ${pct(h.hindsight.median)}; the realistic rule got ${pct(h.reality.median)}; no timing got ${pct(h.any_month.median)}`}
      table={
        <Table
          head={['Way of choosing', 'Middle change', 'Rose', 'Worst case']}
          rows={rows.map((q) => [q.t, pct(q.v.median), plainPct(q.v.share_up), pct(q.v.worst)])}
        />
      }
    >
      <Seg label="Holding time" value={hold} onChange={setHold}
        options={[{ v: '3m', t: '3 months' }, { v: '6m', t: '6 months' }, { v: '12m', t: '12 months' }]} />
      <ul className="mt-3 space-y-2">
        {rows.map((q) => (
          <li key={q.tag}>
            <div className="flex flex-wrap items-baseline justify-between gap-x-3 text-small">
              <span className="text-ink"><span className="font-semibold">{q.tag}.</span> {q.t}</span>
              <span className={cn('font-mono font-semibold tabular-nums', tone(q.v.median))}>{pct(q.v.median)}</span>
            </div>
            <div className="mt-1 h-3 rounded-sm bg-surface-2">
              <div className={cn('h-3 rounded-sm', q.v.median >= 0 ? 'bg-royal' : 'bg-amber')}
                style={{ width: `${(Math.abs(q.v.median) / max) * 100}%` }} />
            </div>
            <p className="text-caption text-ink-muted">Rose {plainPct(q.v.share_up)} of the time. Worst case {pct(q.v.worst)}.</p>
          </li>
        ))}
      </ul>
      <p className="mt-2 text-small text-ink-secondary">
        Middle change after holding for {h.hold_months} months, tested on {h.test_years[0]} to {h.test_years[1]}. The realistic
        rule could only look at years before each test year.
      </p>
    </Card>
  );
}

type Pcts = { p10: number; p25: number; p50: number; p75: number; p90: number };
/** Box and line for each row on one shared % axis; the dashed line is today's price. */
function RangeChart({ rows, label }: { rows: { t: string; r: Pcts }[]; label: string }) {
  const [ref, W] = useWidth();
  const L = 12, R = 12, rowH = 58, T = 30;
  const H = T + rows.length * rowH + 26;
  const lo = Math.min(0, ...rows.map((q) => q.r.p10)), hi = Math.max(0, ...rows.map((q) => q.r.p90));
  const pad = (hi - lo) * 0.06;
  const x = (v: number) => L + ((W - L - R) * (v - lo + pad)) / (hi - lo + 2 * pad);
  const step = [0.05, 0.1, 0.2, 0.25, 0.5, 1].find((q) => (hi - lo) / q <= 7) ?? 2;
  const ticks: number[] = [];
  for (let t = Math.ceil(lo / step) * step; t <= hi + 1e-9; t += step) ticks.push(Math.round(t * 100) / 100);
  return (
    <div ref={ref} className="mt-3">
    <svg viewBox={`0 0 ${W} ${H}`} width="100%" role="img" aria-label={label} className="block h-auto text-ink-muted">
      {ticks.map((t) => (
        <g key={t}>
          <line x1={x(t)} x2={x(t)} y1={T} y2={H - 24} stroke="var(--border)" strokeWidth="1" />
          <text x={x(t)} y={H - 6} textAnchor="middle" fontSize="12" fill="currentColor" className="font-mono">
            {t > 0 ? '+' : ''}{plainPct(t)}
          </text>
        </g>
      ))}
      <line x1={x(0)} x2={x(0)} y1={18} y2={H - 24} stroke="currentColor" strokeWidth="1.5" strokeDasharray="5 4" />
      <text x={x(0)} y={12} textAnchor={x(0) < 60 ? 'start' : 'middle'} fontSize="12" className="fill-ink">Today&apos;s price</text>
      {rows.map((q, i) => {
        const cy = T + i * rowH + 36;
        return (
          <g key={q.t}>
            <text x={L} y={cy - 16} fontSize="12" className="fill-ink" stroke="#fff" strokeWidth="4" paintOrder="stroke">{q.t}</text>
            <line x1={x(q.r.p10)} x2={x(q.r.p90)} y1={cy} y2={cy} stroke="currentColor" strokeWidth="2" />
            <line x1={x(q.r.p10)} x2={x(q.r.p10)} y1={cy - 6} y2={cy + 6} stroke="currentColor" strokeWidth="2" />
            <line x1={x(q.r.p90)} x2={x(q.r.p90)} y1={cy - 6} y2={cy + 6} stroke="currentColor" strokeWidth="2" />
            <rect x={x(q.r.p25)} y={cy - 9} width={Math.max(x(q.r.p75) - x(q.r.p25), 2)} height="18" rx="3" fill="#1E5EFF" fillOpacity={i === 0 ? 0.9 : 0.45} />
            <path d={`M${x(q.r.p50)},${cy - 9} l8,9 l-8,9 l-8,-9 Z`} fill="#fff" stroke="#0B1F3A" strokeWidth="2" />
          </g>
        );
      })}
    </svg>
    </div>
  );
}

// ---- 7. history-based range -------------------------------------------------------
function RangeView() {
  const { metal, cur, d } = useChoice();
  const [hz, setHz] = React.useState<'1y' | '5y'>('1y');
  const n = d.now;
  const block = n.ranges[hz];
  const r = block.similar ?? block.all_history;
  if (!r) return null;
  const why = [
    block.similar_conditions.includes('trend') && `the price was ${n.trend_up ? 'above' : 'below'} its 12-month average`,
    block.similar_conditions.includes('momentum') && `it was ${n.momentum_up ? 'higher' : 'lower'} than 3 months before`,
    block.similar_conditions.includes('inflation') && `US inflation was ${n.high_inflation ? '4% or more' : 'below 4%'}`,
  ].filter(Boolean).join(', ');
  const years = hz === '1y' ? '1 year' : '5 years';
  return (
    <Card
      title={`${NAMES[metal]}, ${years} after similar past months: between ${pct(r.p25, 0)} and ${pct(r.p75, 0)} half of the time. This is history, not a forecast`}
      table={
        <Table
          head={['What happened', 'Change', `Price it would mean (${cur === 'inr' ? '₹' : 'US$'})`]}
          rows={[
            ['1 in 10 cases did worse than', pct(r.p10), money(r.price.p10, cur)],
            ['1 in 4 cases did worse than', pct(r.p25), money(r.price.p25, cur)],
            ['Middle case', pct(r.p50), money(r.price.p50, cur)],
            ['1 in 4 cases did better than', pct(r.p75), money(r.price.p75, cur)],
            ['1 in 10 cases did better than', pct(r.p90), money(r.price.p90, cur)],
            ['Worst case', pct(r.worst), '—'],
            ['Best case', pct(r.best), '—'],
          ]}
        />
      }
      side={
        <>
      <ul className="space-y-1 text-small text-ink-secondary">
        <li><span className="font-semibold text-ink">Blue box, half of the cases:</span> {pct(r.p25, 0)} to {pct(r.p75, 0)} ({money(r.price.p25, cur)} to {money(r.price.p75, cur)}).</li>
        <li><span className="font-semibold text-ink">Thin line, 8 cases in 10:</span> {pct(r.p10, 0)} to {pct(r.p90, 0)}.</li>
        <li><span className="font-semibold text-ink">Diamond, middle case:</span> {pct(r.p50, 0)}. The price was higher {plainPct(r.share_up)} of the time. Worst case: {pct(r.worst, 0)}.</li>
      </ul>
      <p className="text-caption text-ink-muted">
        From {r.n} past months since 1975 when, like in {LAST}, {why || 'all months are counted'}. The periods overlap, so the
        real number of separate cases is much smaller. News and events are not part of this.
      </p>
        </>
      }
    >
      <Seg label="Period" value={hz} onChange={setHz} options={[{ v: '1y', t: '1 year later' }, { v: '5y', t: '5 years later' }]} />
      <RangeChart
        rows={[
          ...(block.similar ? [{ t: `Months like ${LAST} (${block.similar.n} cases)`, r: block.similar }] : []),
          { t: `All months since 1975 (${block.all_history.n} cases)`, r: block.all_history },
        ]}
        label={`History-based range for ${years} later. Half of the cases were between ${pct(r.p25, 0)} and ${pct(r.p75, 0)}. Eight in ten were between ${pct(r.p10, 0)} and ${pct(r.p90, 0)}. The middle case was ${pct(r.p50, 0)}.`}
      />
    </Card>
  );
}

export function MetalBlock({ view }: { view: MetalEmbed['view'] }) {
  switch (view) {
    case 'chooser': return <SwitchView />;
    case 'price': return <PriceView />;
    case 'now': return <NowView />;
    case 'calculator': return <CalculatorView />;
    case 'decades': return <DecadesView />;
    case 'below-peak': return <BelowPeakView />;
    case 'months': return <MonthsView />;
    case 'heatmap': return <HeatmapView />;
    case 'hindsight': return <HindsightView />;
    case 'range': return <RangeView />;
  }
}
