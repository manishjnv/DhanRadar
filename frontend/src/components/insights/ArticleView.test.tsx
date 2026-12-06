import { render, screen } from '@testing-library/react';
import type { InsightMeta, ParsedArticle } from '@/features/articles/types';
import { ArticleView } from './ArticleView';

vi.mock('./CalculatorEmbed', () => ({
  CalculatorEmbed: ({ slug }: { slug: string }) => <div>calc:{slug}</div>,
}));

const META: InsightMeta = {
  slug: 'demo',
  title: 'Demo article title',
  summary: 'Demo summary.',
  keyPoints: ['Point one', 'Point two', 'Point three'],
  type: 'concept',
  layout: 'single',
  tags: [],
  author: 'DhanRadar',
  publishedAt: '2026-12-06',
  dataAsOf: '2026-12-06',
  status: 'draft',
  relatedCalculators: ['sip'],
};

const ARTICLE: ParsedArticle = {
  intro: [{ kind: 'markdown', text: 'Intro words.' }],
  sections: [{ id: 'the-data', title: 'The data', blocks: [{ kind: 'markdown', text: 'Body words.' }] }],
};

describe('ArticleView', () => {
  it('renders title, key points, draft pill and sections', () => {
    render(<ArticleView meta={META} article={ARTICLE} />);
    expect(screen.getByRole('heading', { level: 1, name: 'Demo article title' })).toBeInTheDocument();
    expect(screen.getByText('Point two')).toBeInTheDocument();
    expect(screen.getByText('Draft')).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 2, name: 'The data' })).toBeInTheDocument();
    expect(screen.getByText('Body words.')).toBeInTheDocument();
    expect(screen.getByText('Published 6 Dec 2026')).toBeInTheDocument();
  });

  it('renders the disclosure and the related calculator link', () => {
    render(<ArticleView meta={META} article={ARTICLE} />);
    expect(screen.getByText(/They are not a forecast/)).toBeInTheDocument();
    expect(screen.getByText(/not investment advice/i, { selector: 'p, span, div' })).toBeInTheDocument();
    const link = document.querySelector('a[href="/calculators/sip"]');
    expect(link).not.toBeNull();
  });

  it('shows no Draft pill for a live article', () => {
    render(<ArticleView meta={{ ...META, status: 'live' }} article={ARTICLE} />);
    expect(screen.queryByText('Draft')).toBeNull();
  });
});
