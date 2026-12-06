import { describe, it, expect } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { METAL_VIEWS } from '@/features/articles/types';
import data from '@/content/insights/gold-silver-50-years.data.json';
import { MetalBlock, grow, money, pct, ym } from './MetalBlocks';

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

  it.each(METAL_VIEWS)('renders view "%s" for every metal and currency', (view) => {
    render(<MetalBlock view="chooser" />);
    render(<MetalBlock view={view} />);
    for (const name of [/Silver/, /US dollars/, /Gold/, /Rupees/]) {
      fireEvent.click(screen.getAllByRole('button', { name })[0]);
      expect(document.body.textContent).not.toMatch(/NaN|undefined|Infinity/);
    }
  });
});
