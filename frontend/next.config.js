/** @type {import('next').NextConfig} */
const nextConfig = {
  output: "standalone",

  // API calls to /api/* are proxied to the FastAPI backend (internal docker network).
  // In production this routing is handled by cloudflared ingress rules.
  // In local dev you may use Next.js rewrites below if needed.
  // rewrites: async () => [
  //   { source: "/api/:path*", destination: "http://dhanradar-fastapi:8000/api/:path*" },
  // ],

  // /dashboard was decommissioned (folded into /mf/portfolio) — redirect any
  // bookmarks / stale links to the new home.
  redirects: async () => [
    { source: "/dashboard", destination: "/mf/portfolio", permanent: true },
  ],

  // B114 — baseline security headers on every response. Cloudflare sets none of
  // these (checked on the live site 2026-12-06). The site has no page meant to be
  // embedded elsewhere, so framing is limited to our own origin.
  // ponytail: no script/style CSP yet — it needs a nonce pass over inline
  // scripts (JSON-LD, Next bootstrap); add when there is a concrete need.
  headers: async () => [
    {
      source: "/:path*",
      headers: [
        { key: "X-Content-Type-Options", value: "nosniff" },
        { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
        { key: "X-Frame-Options", value: "SAMEORIGIN" },
        { key: "Content-Security-Policy", value: "frame-ancestors 'self'" },
        { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
      ],
    },
  ],
};

module.exports = nextConfig;
