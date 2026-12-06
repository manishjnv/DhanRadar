import { describe, it, expect } from 'vitest';
import { isValidIsin, STATIC_PATHS } from './sitemap';

describe('sitemap helpers', () => {
  it('rejects the malformed 11-character ISIN (PENDING_TASKS 2.5)', () => {
    expect(isValidIsin('INF174KA1A9')).toBe(false);
    expect(isValidIsin('INF000X01234')).toBe(true);
  });

  it('lists public pages only, each once', () => {
    expect(STATIC_PATHS).toContain('/');
    expect(STATIC_PATHS).toContain('/calculators/sip');
    expect(new Set(STATIC_PATHS).size).toBe(STATIC_PATHS.length);
    for (const p of STATIC_PATHS) expect(p).not.toMatch(/^\/(admin|login|signup|settings|api)/);
  });
});
