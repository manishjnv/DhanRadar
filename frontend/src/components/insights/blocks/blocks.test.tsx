import { render, screen, fireEvent, within } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';
import { StatCards } from './StatCards';
import { Chart, niceMax, formatValue } from './Chart';
import { DataTable } from './DataTable';
import { Callout } from './Callout';
import { QaCards } from './QaCards';
import { EmbedRenderer } from './EmbedRenderer';
import type { ChartEmbed, DataTableEmbed } from '@/features/articles/types';

const chart: ChartEmbed = {
  name: 'chart',
  kind: 'line',
  title: 'Growth of 10 lakh',
  xLabel: 'Year',
  yLabel: 'Value',
  unit: ' lakh',
  x: ['Y1', 'Y2', 'Y3'],
  series: [
    { label: 'Plan A', values: [11, 12, 14] },
    { label: 'Plan B', values: [10, 13, 21] },
  ],
  source: 'Arithmetic',
  asOf: '2026-12-01',
};

const table: DataTableEmbed = {
  name: 'data-table',
  title: 'Rates',
  columns: [
    { key: 'n', label: 'Name' },
    { key: 'r', label: 'Rate', numeric: true },
  ],
  rows: [
    { n: 'B', r: 9 },
    { n: 'A', r: 12 },
    { n: 'C', r: 3 },
  ],
  source: 'Test',
  asOf: '2026-12-01',
};

describe('StatCards', () => {
  it('renders labels, values and source', () => {
    render(
      <StatCards
        embed={{
          name: 'stat-cards',
          cards: [
            { label: 'Rate', value: '7%', note: 'per year', tip: 'A tip' },
            { label: 'Term', value: '5 yrs' },
          ],
          source: 'AMFI',
          asOf: '2026-12-01',
        }}
      />,
    );
    expect(screen.getByText('Rate')).toBeTruthy();
    expect(screen.getByText('5 yrs')).toBeTruthy();
    expect(screen.getByText('per year')).toBeTruthy();
    expect(screen.getByText('Source: AMFI · 2026-12-01')).toBeTruthy();
  });
});

describe('Chart', () => {
  it('draws one polyline per series, no <title>, and switches to a table', () => {
    const { container } = render(<Chart embed={chart} />);
    expect(container.querySelectorAll('polyline')).toHaveLength(2);
    expect(container.querySelector('title')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Show as table' }));
    const t = screen.getByRole('table');
    for (const v of ['11 lakh', '12 lakh', '14 lakh', '10 lakh', '13 lakh', '21 lakh']) {
      expect(within(t).getByText(v)).toBeTruthy();
    }
    expect(screen.getByRole('button', { name: 'Show as chart' })).toBeTruthy();
  });

  it('shows a tooltip on focus and clears on Escape', () => {
    const { container } = render(<Chart embed={chart} />);
    fireEvent.focus(container.querySelectorAll('rect[tabindex="0"]')[1]!);
    expect(screen.getByRole('status').textContent).toContain('Y2');
    fireEvent.keyDown(screen.getByRole('status').parentElement!, { key: 'Escape' });
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('renders grouped bars', () => {
    const { container } = render(<Chart embed={{ ...chart, kind: 'bar' }} />);
    expect(container.querySelectorAll('rect[class^="fill-"]')).toHaveLength(6);
  });

  it('shows an empty state without data', () => {
    render(<Chart embed={{ ...chart, x: [], series: [] }} />);
    expect(screen.getByText('No data for this chart')).toBeTruthy();
  });

  it('niceMax and formatValue', () => {
    expect(niceMax(0)).toBe(1);
    expect(niceMax(0.7)).toBe(1);
    expect(niceMax(21)).toBe(25);
    expect(niceMax(26)).toBe(50);
    expect(niceMax(101)).toBe(200);
    expect(formatValue(1234567.891, '%')).toBe('12,34,567.89%');
    expect(formatValue(5)).toBe('5');
  });
});

describe('DataTable', () => {
  const firstRow = () => screen.getAllByRole('row')[1]!.textContent;
  it('sorts a numeric column both ways and sets aria-sort', () => {
    render(<DataTable embed={table} />);
    const th = screen.getByRole('columnheader', { name: /Rate/ });
    fireEvent.click(within(th).getByRole('button'));
    expect(firstRow()).toContain('C3');
    expect(th.getAttribute('aria-sort')).toBe('ascending');
    fireEvent.click(within(th).getByRole('button'));
    expect(firstRow()).toContain('A12');
    expect(th.getAttribute('aria-sort')).toBe('descending');
  });
  it('shows an empty state with no rows', () => {
    render(<DataTable embed={{ ...table, rows: [] }} />);
    expect(screen.getByText('No rows to show')).toBeTruthy();
  });
});

describe('Callout and QaCards', () => {
  it('renders the tone label', () => {
    render(<Callout embed={{ name: 'callout', tone: 'limits', title: 'T', body: 'B' }} />);
    expect(screen.getByRole('note')).toBeTruthy();
    expect(screen.getByText('Keep in mind')).toBeTruthy();
  });
  it('renders all answers', () => {
    render(
      <QaCards
        embed={{ name: 'qa-cards', items: [{ q: 'Q1', a: 'A1' }, { q: 'Q2', a: 'A2' }] }}
      />,
    );
    expect(screen.getByText('A1')).toBeTruthy();
    expect(screen.getByText('A2')).toBeTruthy();
  });
});

describe('EmbedRenderer', () => {
  it('calls the calculator prop for a calculator embed', () => {
    const calc = vi.fn((slug: string) => <div>calc-{slug}</div>);
    render(<EmbedRenderer embed={{ name: 'calculator', slug: 'sip' }} calculator={calc} />);
    expect(calc).toHaveBeenCalledWith('sip');
    expect(screen.getByText('calc-sip')).toBeTruthy();
  });
});
