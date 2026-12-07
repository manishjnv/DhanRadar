import { describe, it, expect } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { METAL_VIEWS } from '@/features/articles/types';
import data from '@/content/insights/gold-silver-50-years.data.json';
import { MetalBlock, decades, grow, money, pct, ym } from './MetalBlocks';

describe('MetalBlocks', () => {
  it('formats values with a sign cue that does not depend on colour', () => {
    expect(pct(0.123)).toBe('▲ +12.3%');
    expect(pct(-0.2)).toBe('▼ −20.0%');
    expect(money(2507600, 'inr')).toBe('₹25.08 lakh');
    expect(money(3821, 'usd')).toBe('US$3,821');
    expect(ym('2026-11')).toBe('Nov 2026');
  });

  it('grow() matches the long-run figure of the analysis script', () => {
    const d = data.metals.gold_inr;
    const g = grow(d.series.price, 1975, 1975, 10000);
    expect(Math.round(g.value / 100) * 100).toBe(d.long_run[0].value_of_10000);
    expect(g.perYear).toBeCloseTo(d.long_run[0].growth_per_year, 3);
    expect(g.worst.depth).toBeCloseTo(d.roughness.deepest_fall, 2);
    expect(g.yearsToRecover).toBeCloseTo(6.8, 1);
  });

  it('decades() gives the steady yearly rate for each ten-year block', () => {
    // 10 years at +10% a year, then 10 years flat, then 1 more month.
    const p = Array.from({ length: 242 }, (_, i) => 100 * 1.1 ** (Math.min(i, 120) / 12));
    const d = decades(p, 1980);
    expect(d.map((q) => q.label)).toEqual(['1980s', '1990s', '2000 to now']);
    expect(d[0].perYear).toBeCloseTo(0.1, 6);
    expect(d[1].perYear).toBeCloseTo(0, 6);
    expect(decades(data.metals.gold_inr.series.price, 1975)[0].label).toBe('1975–79');
  });

  it.each(METAL_VIEWS)('renders view "%s" for every metal and currency', (view) => {
    render(<MetalBlock view="chooser" />);
    render(<MetalBlock view={view} />);
    for (const name of [/Silver/, /US dollars/, /Gold/, /Rupees/]) {
      fireEvent.click(screen.getAllByRole('button', { name })[0]);
      expect(document.body.textContent).not.toMatch(/NaN|undefined|Infinity/);
    }
  });
});
