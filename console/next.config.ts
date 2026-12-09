import type { NextConfig } from "next";

const config: NextConfig = {
  poweredByHeader: false,
  // A self-contained server bundle for the container image (deploy/console/Dockerfile).
  output: "standalone",
  devIndicators: false,
  allowedDevOrigins: ["127.0.0.1"],
  reactStrictMode: true,
  // The console talks to the loopback admin API only; no remote images or analytics.
  images: { unoptimized: true },
  async headers() {
    return [
      {
        source: "/:path*",
        headers: [
          { key: "X-Content-Type-Options", value: "nosniff" },
          // same-origin, not no-referrer: with no-referrer browsers send "Origin: null", which the
          // server-action CSRF check (Origin must match Host) rightly refuses.
          { key: "Referrer-Policy", value: "same-origin" },
          { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
          { key: "Cross-Origin-Opener-Policy", value: "same-origin" },
        ],
      },
    ];
  },
};

export default config;
