import * as React from 'react';

/** Real pixel width of a chart box, so chart text keeps one size on every screen. */
export function useWidth(initial = 720) {
  const [w, setW] = React.useState(initial);
  const ro = React.useRef<ResizeObserver | null>(null);
  const ref = React.useCallback((el: HTMLDivElement | null) => {
    ro.current?.disconnect();
    if (!el || typeof ResizeObserver === 'undefined') return;
    ro.current = new ResizeObserver(() => el.clientWidth > 0 && setW(el.clientWidth));
    ro.current.observe(el);
  }, []);
  return [ref, w] as const;
}
