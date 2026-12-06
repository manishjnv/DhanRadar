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

function Card({ title, children, table }: { title: string; children: React.ReactNode; table?: React.ReactNode }) {
  return (
    <figure className="w-full min-w-0 rounded-lg border border-line bg-surface p-3">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <figcaption className="text-small font-semibold text-ink">{title}</figcaption>
        <Switches />
      </div>
      <div className="mt-3">{children}</div>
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
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <Stat label={`Price, ${LAST}`} value={money(n.price, cur)} note={unitOf(key)} />
        <Stat label="From its highest month" value={pct(n.all_time_high.distance)} cls={tone(n.all_time_high.distance)}
          note={`Highest: ${ym(n.all_time_high.month)}`} />
        <Stat label="Last 12 months" value={pct(n.change['12m'])} cls={tone(n.change['12m'])}
          note={`3 months: ${pct(n.change['3m'])}`} />
        <Stat label="Last 5 years" value={pct(n.change['5y'])} cls={tone(n.change['5y'])} />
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
  const W = 720, H = 260, L = 52, R = 8, T = 28, B = 28;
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
    >
      <svg viewBox={`0 0 ${W} ${H}`} width="100%" role="img" className="block h-auto text-ink-muted"
        aria-label={`${NAMES[metal]} price compared with its earlier peak, 1975 to ${LAST}. The deepest fall was ${plainPct(d.roughness.deepest_fall)}. The longest wait to get back was ${longest.years_to_recover} years, from ${ym(longest.peak)} to ${ym(longest.recovered ?? '')}.`}>
        <rect x={x(idx(longest.peak))} y={T} width={x(idx(longest.recovered ?? longest.peak)) - x(idx(longest.peak))} height={H - T - B}
          fill="currentColor" opacity="0.10" />
        {ticks.map((t) => (
          <g key={t}>
            <line x1={L} x2={W - R} y1={y(t)} y2={y(t)} stroke="var(--border)" strokeWidth="1" />
            <text x={L - 6} y={y(t) + 5} textAnchor="end" fontSize="16" fill="currentColor" className="font-mono">{plainPct(t)}</text>
          </g>
        ))}
        {[1980, 1990, 2000, 2010, 2020].map((yr) => (
          <text key={yr} x={x((yr - start) * 12)} y={H - 8} textAnchor="middle" fontSize="16" fill="currentColor" className="font-mono">{yr}</text>
        ))}
        <path d={path} fill="#F5A623" fillOpacity="0.35" stroke="#F5A623" strokeWidth="1.5" />
        <text x={(x(idx(longest.peak)) + x(idx(longest.recovered ?? longest.peak))) / 2} y={18} textAnchor="middle" fontSize="16" fill="currentColor">
          Longest wait: {longest.years_to_recover} years
        </text>
      </svg>
      <p className="mt-2 text-small text-ink-secondary">
        0% means the price was at a new high. The shaded band is the longest wait: a buyer at the {ym(longest.peak)} peak
        saw the same price again only in {ym(longest.recovered ?? '')}.
        {open && ` The price is now ${plainPct(open.depth)} below its ${ym(open.peak)} peak.`}
      </p>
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

// ---- 7. history-based range -------------------------------------------------------
function RangeView() {
  const { metal, cur, d } = useChoice();
  const [hz, setHz] = React.useState<'1y' | '5y'>('1y');
  const n = d.now;
  const block = n.ranges[hz];
  const r = block.similar ?? block.all_history;
  if (!r) return null;
  const lo = Math.min(r.p10, 0), hi = Math.max(r.p90, 0);
  const pos = (v: number) => `${((v - lo) / (hi - lo)) * 100}%`;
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
    >
      <Seg label="Period" value={hz} onChange={setHz} options={[{ v: '1y', t: '1 year later' }, { v: '5y', t: '5 years later' }]} />
      <div className="relative mt-8 h-10" role="img"
        aria-label={`History-based range for ${years} later. Half of the cases were between ${pct(r.p25, 0)} and ${pct(r.p75, 0)}. Eight in ten were between ${pct(r.p10, 0)} and ${pct(r.p90, 0)}. The middle case was ${pct(r.p50, 0)}.`}>
        <div className="absolute top-[18px] h-1 rounded bg-ink-muted/50" style={{ left: pos(r.p10), right: `calc(100% - ${pos(r.p90)})` }} />
        <div className="absolute top-3 h-4 rounded-sm bg-royal/70" style={{ left: pos(r.p25), right: `calc(100% - ${pos(r.p75)})` }} />
        <div className="absolute top-1 h-8 w-0.5 bg-ink" style={{ left: pos(r.p50) }} />
        <div className="absolute -top-6 -translate-x-1/2 text-caption text-ink" style={{ left: pos(0) }}>Today ▼</div>
        <div className="absolute top-0 h-10 border-l border-dashed border-ink" style={{ left: pos(0) }} />
      </div>
      <div className="mt-1 flex justify-between font-mono text-caption tabular-nums text-ink-muted">
        <span>{pct(r.p10, 0)}</span>
        <span>{pct(r.p90, 0)}</span>
      </div>
      <ul className="mt-2 space-y-0.5 text-small text-ink-secondary">
        <li><span className="font-semibold text-ink">Thick bar, half of the cases:</span> {pct(r.p25, 0)} to {pct(r.p75, 0)} ({money(r.price.p25, cur)} to {money(r.price.p75, cur)}).</li>
        <li><span className="font-semibold text-ink">Thin line, 8 cases in 10:</span> {pct(r.p10, 0)} to {pct(r.p90, 0)}.</li>
        <li><span className="font-semibold text-ink">Tall mark, middle case:</span> {pct(r.p50, 0)}. The price was higher {plainPct(r.share_up)} of the time. Worst case: {pct(r.worst, 0)}.</li>
      </ul>
      <p className="mt-2 text-caption text-ink-muted">
        From {r.n} past months since 1975 when, like in {LAST}, {why || 'all months are counted'}. The periods overlap, so the
        real number of separate cases is much smaller. News and events are not part of this.
      </p>
    </Card>
  );
}

export function MetalBlock({ view }: { view: MetalEmbed['view'] }) {
  switch (view) {
    case 'chooser': return <SwitchView />;
    case 'now': return <NowView />;
    case 'calculator': return <CalculatorView />;
    case 'below-peak': return <BelowPeakView />;
    case 'months': return <MonthsView />;
    case 'hindsight': return <HindsightView />;
    case 'range': return <RangeView />;
  }
}
