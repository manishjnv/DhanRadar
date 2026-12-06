import { describe, it, expect } from 'vitest';
import { parseArticle, parseEmbed, slugifyHeading, articleWordCount } from './parse';

const callout = '{"name":"callout","tone":"takeaway","title":"T","body":"B"}';
const fence = (s: string) => '```embed\n' + s + '\n```';

describe('slugifyHeading', () => {
  it('makes url-safe ids', () => {
    expect(slugifyHeading('The data')).toBe('the-data');
    expect(slugifyHeading('Try it!')).toBe('try-it');
    expect(slugifyHeading('  Method & sources ')).toBe('method-sources');
  });
});

describe('parseArticle', () => {
  it('splits intro and sections, drops the leading title', () => {
    const a = parseArticle('# Title\n\nHello there.\n\n## One\n\ntext one\n\n## Two\n\ntext two');
    expect(a.intro).toEqual([{ kind: 'markdown', text: '\nHello there.\n' }]);
    expect(a.sections.map((s) => s.id)).toEqual(['one', 'two']);
    expect(articleWordCount(a)).toBe(6);
  });

  it('parses an embed block', () => {
    const a = parseArticle(`## A\n\n${fence(callout)}\n`);
    expect(a.sections[0].blocks).toEqual([
      { kind: 'embed', embed: { name: 'callout', tone: 'takeaway', title: 'T', body: 'B' } },
    ]);
  });

  it('throws on an unknown embed name', () => {
    expect(() => parseArticle(fence('{"name":"script"}'))).toThrow(/unknown name/);
  });

  it('throws on a chart with mismatched series length', () => {
    const bad = JSON.stringify({
      name: 'chart', kind: 'line', title: 't', xLabel: 'x', yLabel: 'y', source: 's', asOf: 'a',
      x: ['a', 'b'], series: [{ label: 'S', values: [1] }],
    });
    expect(() => parseEmbed(bad)).toThrow(/chart.*series\.values/);
  });

  it('does not treat ## inside a code fence as a heading', () => {
    const a = parseArticle('## Real\n\n```js\n## not a heading\n```\n');
    expect(a.sections).toHaveLength(1);
    expect(a.sections[0].blocks[0]).toMatchObject({ kind: 'markdown' });
  });

  it('gives duplicate heading ids a numeric suffix', () => {
    const a = parseArticle('## Same\n\na\n\n## Same\n\nb\n\n## Same\n\nc');
    expect(a.sections.map((s) => s.id)).toEqual(['same', 'same-2', 'same-3']);
  });
});
