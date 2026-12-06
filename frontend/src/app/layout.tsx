/**
 * Root layout — DhanRadar
 *
 * Brand fonts are self-hosted via next/font (no layout shift, no extra request,
 * no Google round-trip for Geist): Geist Sans + Geist Mono from the official
 * `geist` package, Instrument Serif (editorial accent) from next/font/google.
 * Each exposes a CSS variable (--font-geist-sans / --font-geist-mono /
 * --font-instrument-serif) that the token pipeline references as the FIRST
 * family in tokens.json → tokens.css (--dr-font-*) + the Tailwind preset.
 *
 * DO NOT switch to Manrope or Inter — Geist + warm palette is the canonical
 * brand identity (tokens.json, architecture non-negotiable #8).
 */
import type { Metadata } from 'next';
import { GeistSans } from 'geist/font/sans';
import { GeistMono } from 'geist/font/mono';
import { Instrument_Serif } from 'next/font/google';
import { Providers } from './providers';
import { DevBanner } from '@/components/site/DevBanner';
import { TickerBar } from '@/components/site/TickerBar';
import { SITE_URL } from '@/features/mf/fundMetadata';
import './globals.css';
import '@/styles/tokens.css';

const instrumentSerif = Instrument_Serif({
  subsets: ['latin'],
  weight: '400',
  style: ['normal', 'italic'],
  variable: '--font-instrument-serif',
  display: 'swap',
});

// Site-wide SEO defaults (PENDING_TASKS 2.1/2.3). `metadataBase` makes every
// relative metadata URL absolute; `alternates.canonical: './'` resolves against
// each route's own pathname, so every page gets a self-canonical with the query
// string dropped. The default share image is the file-convention
// `app/opengraph-image.png`. A page that sets its own `openGraph` object in a
// nested segment replaces the default, so those pages name the image themselves.
export const metadata: Metadata = {
  metadataBase: new URL(SITE_URL),
  title: 'DhanRadar',
  description:
    'Educational mutual fund data for India: fund pages, comparisons, calculators and market mood. Explainable and never investment advice.',
  alternates: { canonical: './' },
  openGraph: { siteName: 'DhanRadar', type: 'website', locale: 'en_IN' },
  twitter: { card: 'summary_large_image' },
};

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    // Font variables scoped on <html> so --dr-font-* resolve to the self-hosted
    // brand faces everywhere; `font-sans` applies Geist Sans by default.
    <html
      lang="en"
      // overflow-x-clip: guard against document-level horizontal scroll on
      // mobile. Nested scroll-snap carousels (e.g. Fund Detail "Similar Funds")
      // leak phantom horizontal overflow to the viewport on real mobile Chrome,
      // letting the whole page drag sideways (made obvious by the fixed dev
      // banner clipping on the left). `clip` (not `hidden`) stops it without
      // creating a scroll container — sticky headers and internal
      // overflow-x-auto carousels/tables keep working.
      className={`${GeistSans.variable} ${GeistMono.variable} ${instrumentSerif.variable} overflow-x-clip`}
    >
      <body className="font-sans bg-bg text-ink antialiased overflow-x-clip">
        <Providers>
          {/* Global pre-release notice — fixed bar; publishes its height as
              --dev-banner-h so the wrapper below reserves space, SiteHeader
              offsets its sticky top, and AppShell shrinks its viewport height. */}
          <DevBanner />
          <div style={{ paddingTop: 'var(--dev-banner-h, 0px)' }}>
            <TickerBar />
            {children}
          </div>
        </Providers>
      </body>
    </html>
  );
}
