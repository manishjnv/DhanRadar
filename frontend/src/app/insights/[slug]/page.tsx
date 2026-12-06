import type { Metadata } from 'next';
import { notFound } from 'next/navigation';
import { MaybeShell } from '@/components/ui/MaybeShell';
import { ArticleView } from '@/components/insights/ArticleView';
import { getInsight, visibleInsights } from '@/content/insights/registry';
import { loadInsightMarkdown } from '@/content/insights/load';
import { parseArticle } from '@/features/articles/parse';
import { buildArticleJsonLd } from '@/features/articles/jsonld';

export const dynamicParams = false;

export function generateStaticParams() {
  return visibleInsights().map((a) => ({ slug: a.slug }));
}

function find(slug: string) {
  const meta = getInsight(slug);
  return meta && visibleInsights().some((a) => a.slug === slug) ? meta : undefined;
}

export function generateMetadata({ params }: { params: { slug: string } }): Metadata {
  const meta = find(params.slug);
  if (!meta) return {};
  const title = `${meta.title} — DhanRadar Insights`;
  return {
    title,
    description: meta.summary,
    openGraph: {
      type: 'article',
      title,
      description: meta.summary,
      images: ['/opengraph-image.png'],
      siteName: 'DhanRadar',
      publishedTime: meta.publishedAt,
      modifiedTime: meta.updatedAt ?? meta.publishedAt,
    },
    ...(meta.status === 'draft' ? { robots: { index: false, follow: false } } : {}),
  };
}

export default function InsightPage({ params }: { params: { slug: string } }) {
  const meta = find(params.slug);
  if (!meta) notFound();
  const article = parseArticle(loadInsightMarkdown(meta.slug));
  // Question cards on the page are also given to search engines (same text, nothing extra).
  const faq = [...article.intro, ...article.sections.flatMap((x) => x.blocks)].flatMap((b) =>
    b.kind === 'embed' && b.embed.name === 'qa-cards' ? [...b.embed.items] : [],
  );
  return (
    <MaybeShell maxWidth="full">
      <script
        type="application/ld+json"
        // eslint-disable-next-line react/no-danger
        dangerouslySetInnerHTML={{ __html: JSON.stringify(buildArticleJsonLd(meta)) }}
      />
      {faq.length > 0 && (
        <script
          type="application/ld+json"
          // eslint-disable-next-line react/no-danger
          dangerouslySetInnerHTML={{
            __html: JSON.stringify({
              '@context': 'https://schema.org',
              '@type': 'FAQPage',
              mainEntity: faq.map((i) => ({
                '@type': 'Question',
                name: i.q,
                acceptedAnswer: { '@type': 'Answer', text: i.a },
              })),
            }),
          }}
        />
      )}
      <ArticleView meta={meta} article={article} />
    </MaybeShell>
  );
}
