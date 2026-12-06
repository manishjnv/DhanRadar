'use client';

import * as React from 'react';

export interface TabSection {
  id: string;
  title: string;
  content: React.ReactNode;
}

export function ArticleTabs({ sections }: { sections: TabSection[] }) {
  const [active, setActive] = React.useState(0);
  // Server HTML and no-JS show every panel; hiding starts only after mount.
  const [mounted, setMounted] = React.useState(false);
  const listRef = React.useRef<HTMLDivElement>(null);
  const ids = sections.map((s) => s.id).join('|');

  const activate = React.useCallback(
    (i: number, focus = false) => {
      setActive(i);
      history.replaceState(null, '', `#${sections[i].id}`);
      if (focus) document.getElementById(`tab-${sections[i].id}`)?.focus();
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [ids],
  );

  React.useEffect(() => {
    setMounted(true);
    const fromHash = () => {
      const id = decodeURIComponent(window.location.hash.slice(1));
      const i = sections.findIndex((s) => s.id === id);
      if (i >= 0) setActive(i);
    };
    fromHash();
    window.addEventListener('hashchange', fromHash);
    return () => window.removeEventListener('hashchange', fromHash);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ids]);

  const onKeyDown = (e: React.KeyboardEvent) => {
    const n = sections.length;
    let next = -1;
    if (e.key === 'ArrowRight') next = (active + 1) % n;
    else if (e.key === 'ArrowLeft') next = (active - 1 + n) % n;
    else if (e.key === 'Home') next = 0;
    else if (e.key === 'End') next = n - 1;
    if (next < 0) return;
    e.preventDefault();
    activate(next, true);
  };

  const goNext = () => {
    activate(active + 1);
    listRef.current?.scrollIntoView({ block: 'start' });
  };

  return (
    <div>
      {/* eslint-disable-next-line jsx-a11y/interactive-supports-focus -- the tabs inside are focusable (roving tabindex) */}
      <div
        ref={listRef}
        role="tablist"
        aria-label="Article sections"
        onKeyDown={onKeyDown}
        className="flex gap-1 overflow-x-auto whitespace-nowrap border-b border-line print:hidden"
      >
        {sections.map((s, i) => {
          const on = i === active;
          return (
            <button
              key={s.id}
              type="button"
              role="tab"
              id={`tab-${s.id}`}
              aria-controls={`panel-${s.id}`}
              aria-selected={on}
              tabIndex={on ? 0 : -1}
              onClick={() => activate(i)}
              className={`px-3 py-2 text-small font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-royal/40 ${
                on ? 'text-ink border-b-2 border-royal' : 'text-ink-muted hover:text-ink'
              }`}
            >
              {s.title}
            </button>
          );
        })}
      </div>
      {sections.map((s, i) => (
        <div
          key={s.id}
          role="tabpanel"
          id={`panel-${s.id}`}
          aria-labelledby={`tab-${s.id}`}
          tabIndex={0}
          hidden={mounted && i !== active}
          className="pt-4 focus-visible:outline-none print:!block"
        >
          <h2 className="sr-only print:not-sr-only print:text-h2">{s.title}</h2>
          {s.content}
          <div className="mt-4 flex flex-wrap items-center gap-3 border-t border-line pt-3 print:hidden">
            <span className="font-mono text-caption text-ink-muted">
              Section {i + 1} of {sections.length}
            </span>
            {i < sections.length - 1 && (
              <button
                type="button"
                onClick={goNext}
                className="rounded border border-line bg-surface px-3 py-1 text-small font-medium text-ink hover:border-royal focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-royal/40"
              >
                Next: {sections[i + 1].title}
              </button>
            )}
            <button
              type="button"
              onClick={() => listRef.current?.scrollIntoView({ block: 'start' })}
              className="rounded text-small font-medium text-royal underline underline-offset-2 hover:text-royal/80 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-royal/40"
            >
              Back to tabs
            </button>
          </div>
        </div>
      ))}
    </div>
  );
}
