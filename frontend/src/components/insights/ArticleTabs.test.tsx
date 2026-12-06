import { render, screen, fireEvent, act } from '@testing-library/react';
import { ArticleTabs } from './ArticleTabs';

const SECTIONS = [
  { id: 'one', title: 'First', content: <p>alpha text</p> },
  { id: 'two', title: 'Second', content: <p>beta text</p> },
  { id: 'three', title: 'Third', content: <p>gamma text</p> },
];

afterEach(() => {
  window.location.hash = '';
});

describe('ArticleTabs', () => {
  it('has every panel text in the document', () => {
    render(<ArticleTabs sections={SECTIONS} />);
    for (const t of ['alpha text', 'beta text', 'gamma text']) {
      expect(screen.getByText(t)).toBeInTheDocument();
    }
  });

  it('after mount only the first panel is visible', () => {
    render(<ArticleTabs sections={SECTIONS} />);
    const panels = document.querySelectorAll('[role="tabpanel"]');
    expect(panels[0]).not.toHaveAttribute('hidden');
    expect(panels[1]).toHaveAttribute('hidden');
    expect(panels[2]).toHaveAttribute('hidden');
    expect(screen.getByRole('tablist', { name: 'Article sections' })).toBeInTheDocument();
  });

  it('click shows the second panel and sets aria-selected', () => {
    render(<ArticleTabs sections={SECTIONS} />);
    fireEvent.click(screen.getByRole('tab', { name: 'Second' }));
    expect(screen.getByRole('tab', { name: 'Second' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('tab', { name: 'First' })).toHaveAttribute('aria-selected', 'false');
    expect(document.getElementById('panel-two')).not.toHaveAttribute('hidden');
    expect(document.getElementById('panel-one')).toHaveAttribute('hidden');
  });

  it('ArrowRight moves to the next tab', () => {
    render(<ArticleTabs sections={SECTIONS} />);
    fireEvent.keyDown(screen.getByRole('tab', { name: 'First' }), { key: 'ArrowRight' });
    expect(screen.getByRole('tab', { name: 'Second' })).toHaveAttribute('aria-selected', 'true');
  });

  it('a #id hash at mount selects that tab', () => {
    window.location.hash = '#three';
    render(<ArticleTabs sections={SECTIONS} />);
    expect(screen.getByRole('tab', { name: 'Third' })).toHaveAttribute('aria-selected', 'true');
    expect(document.getElementById('panel-three')).not.toHaveAttribute('hidden');
  });

  it('Next button activates the next tab', () => {
    window.HTMLElement.prototype.scrollIntoView = () => {};
    render(<ArticleTabs sections={SECTIONS} />);
    act(() => {
      fireEvent.click(screen.getByRole('button', { name: 'Next: Second' }));
    });
    expect(screen.getByRole('tab', { name: 'Second' })).toHaveAttribute('aria-selected', 'true');
  });
});
