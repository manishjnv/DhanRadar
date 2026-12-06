import type * as React from 'react';
import type { Embed } from '@/features/articles/types';
import { StatCards } from './StatCards';
import { Chart } from './Chart';
import { DataTable } from './DataTable';
import { Callout } from './Callout';
import { QaCards } from './QaCards';
import { MetalBlock } from './MetalBlocks';

export function EmbedRenderer({
  embed,
  calculator,
}: {
  embed: Embed;
  calculator?: (slug: string) => React.ReactNode;
}) {
  switch (embed.name) {
    case 'metal':
      return <MetalBlock view={embed.view} />;
    case 'stat-cards':
      return <StatCards embed={embed} />;
    case 'chart':
      return <Chart embed={embed} />;
    case 'data-table':
      return <DataTable embed={embed} />;
    case 'callout':
      return <Callout embed={embed} />;
    case 'qa-cards':
      return <QaCards embed={embed} />;
    case 'calculator':
      return <>{calculator ? calculator(embed.slug) : null}</>;
    default: {
      const _exhaustive: never = embed;
      return _exhaustive;
    }
  }
}
