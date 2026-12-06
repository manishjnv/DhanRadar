import { EMBED_NAMES, METAL_VIEWS, type ArticleSection, type Block, type Embed, type ParsedArticle } from './types';

export function slugifyHeading(text: string): string {
  return text.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '');
}

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v);
const isStr = (v: unknown): v is string => typeof v === 'string';
const isNum = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v);

function need(ok: boolean, name: string, field: string, what: string): void {
  if (!ok) throw new Error(`embed "${name}": field "${field}" ${what}`);
}

export function parseEmbed(json: string): Embed {
  let raw: unknown;
  try {
    raw = JSON.parse(json);
  } catch (e) {
    throw new Error(`embed: invalid JSON (${(e as Error).message})`);
  }
  if (!isObj(raw)) throw new Error('embed: must be a JSON object');
  const name = raw.name;
  if (!isStr(name) || !(EMBED_NAMES as readonly string[]).includes(name)) {
    throw new Error(`embed: unknown name "${String(name)}"`);
  }
  const sourced = () => {
    need(isStr(raw.source) && raw.source !== '', name, 'source', 'must be a non-empty string');
    need(isStr(raw.asOf) && raw.asOf !== '', name, 'asOf', 'must be a non-empty string');
  };
  switch (name) {
    case 'stat-cards': {
      sourced();
      const c = raw.cards;
      need(Array.isArray(c) && c.length >= 2 && c.length <= 4, name, 'cards', 'must hold 2 to 4 cards');
      for (const card of c as unknown[]) {
        need(isObj(card) && isStr(card.label) && isStr(card.value), name, 'cards', 'each card needs string label and value');
      }
      break;
    }
    case 'chart': {
      sourced();
      need(raw.kind === 'line' || raw.kind === 'bar', name, 'kind', 'must be "line" or "bar"');
      for (const f of ['title', 'xLabel', 'yLabel']) need(isStr(raw[f]), name, f, 'must be a string');
      const x = raw.x;
      need(Array.isArray(x) && x.length > 0 && x.every(isStr), name, 'x', 'must be a non-empty string array');
      const s = raw.series;
      need(Array.isArray(s) && s.length >= 1 && s.length <= 4, name, 'series', 'must hold 1 to 4 series');
      for (const se of s as unknown[]) {
        need(isObj(se) && isStr(se.label) && Array.isArray(se.values), name, 'series', 'each series needs label and values');
        const v = (se as { values: unknown[] }).values;
        need(v.length === (x as unknown[]).length, name, 'series.values', 'length must equal x length');
        need(v.every(isNum), name, 'series.values', 'must be finite numbers');
      }
      break;
    }
    case 'metal':
      need((METAL_VIEWS as readonly string[]).includes(raw.view as string), name, 'view', 'must be a known view');
      break;
    case 'data-table': {
      sourced();
      need(isStr(raw.title), name, 'title', 'must be a string');
      const cols = raw.columns;
      need(Array.isArray(cols) && cols.length > 0, name, 'columns', 'must be non-empty');
      for (const col of cols as unknown[]) {
        need(isObj(col) && isStr(col.key) && isStr(col.label), name, 'columns', 'each column needs string key and label');
      }
      const rows = raw.rows;
      need(Array.isArray(rows) && rows.length > 0, name, 'rows', 'must be non-empty');
      for (const row of rows as unknown[]) {
        need(isObj(row), name, 'rows', 'each row must be an object');
        for (const col of cols as { key: string }[]) {
          const v = (row as Record<string, unknown>)[col.key];
          need(isStr(v) || isNum(v), name, 'rows', `row is missing column "${col.key}"`);
        }
      }
      break;
    }
    case 'callout':
      need(['takeaway', 'limits', 'example', 'definition'].includes(raw.tone as string), name, 'tone', 'is not a valid tone');
      need(isStr(raw.title), name, 'title', 'must be a string');
      need(isStr(raw.body), name, 'body', 'must be a string');
      break;
    case 'qa-cards': {
      const it = raw.items;
      need(Array.isArray(it) && it.length >= 1, name, 'items', 'must hold at least 1 item');
      for (const i of it as unknown[]) need(isObj(i) && isStr(i.q) && isStr(i.a), name, 'items', 'each item needs q and a');
      break;
    }
    case 'calculator':
      need(isStr(raw.slug) && raw.slug !== '', name, 'slug', 'must be a non-empty string');
      break;
  }
  return raw as unknown as Embed;
}

export function parseArticle(markdown: string): ParsedArticle {
  const intro: Block[] = [];
  const sections: ArticleSection[] = [];
  const used = new Map<string, number>();
  let target: Block[] = intro;
  let buf: string[] = [];
  const flush = () => {
    const text = buf.join('\n');
    if (text.trim()) target.push({ kind: 'markdown', text });
    buf = [];
  };

  let fence: 'embed' | 'code' | null = null;
  let embedLines: string[] = [];
  let firstLine = true;
  for (const line of markdown.replace(/\r\n/g, '\n').split('\n')) {
    if (fence === 'embed') {
      if (line.trimEnd() === '```') {
        target.push({ kind: 'embed', embed: parseEmbed(embedLines.join('\n')) });
        fence = null;
        embedLines = [];
      } else embedLines.push(line);
      continue;
    }
    if (fence === 'code') {
      buf.push(line);
      if (line.trimStart().startsWith('```')) fence = null;
      continue;
    }
    if (line.trimEnd() === '```embed') {
      flush();
      fence = 'embed';
      continue;
    }
    if (line.trimStart().startsWith('```')) {
      fence = 'code';
      buf.push(line);
      continue;
    }
    if (firstLine && line.startsWith('# ')) {
      firstLine = false;
      continue;
    }
    if (line.trim()) firstLine = false;
    if (line.startsWith('## ')) {
      flush();
      const title = line.slice(3).trim();
      const base = slugifyHeading(title);
      const n = (used.get(base) ?? 0) + 1;
      used.set(base, n);
      const blocks: Block[] = [];
      sections.push({ id: n === 1 ? base : `${base}-${n}`, title, blocks });
      target = blocks;
      continue;
    }
    buf.push(line);
  }
  if (fence === 'embed') throw new Error('embed: unclosed ```embed block');
  flush();
  return { intro, sections };
}

export function articleWordCount(a: ParsedArticle): number {
  const blocks = [...a.intro, ...a.sections.flatMap((s) => s.blocks)];
  return blocks.reduce(
    (n, b) => (b.kind === 'markdown' ? n + b.text.split(/\s+/).filter(Boolean).length : n),
    0,
  );
}
