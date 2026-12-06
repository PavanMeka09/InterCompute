const origin = process.env.INTERCOMPUTE_COORDINATOR_URL?.replace(/\/$/, "");
if (origin && !/^https:\/\/[^/?#@\s]+$/.test(origin)) {
  throw new Error("INTERCOMPUTE_COORDINATOR_URL must be an HTTPS origin.");
}

export const config = {
  framework: null,
  buildCommand: "node scripts/build-site.mjs",
  outputDirectory: ".vercel-static",
  rewrites: [
    ...(origin ? [
      { source: "/dashboard", destination: `${origin}/` },
      { source: "/api/login", destination: `${origin}/api/login` },
      { source: "/api/logout", destination: `${origin}/api/logout` },
      { source: "/api/state", destination: `${origin}/api/state` },
      { source: "/api/jobs", destination: `${origin}/api/jobs` },
      { source: "/api/cancel/:id", destination: `${origin}/api/cancel/:id` },
      { source: "/api/models/:id", destination: `${origin}/api/models/:id` },
      { source: "/api/frames/:id", destination: `${origin}/api/frames/:id` },
      { source: "/api/renders/:id", destination: `${origin}/api/renders/:id` },
    ] : [{ source: "/dashboard", destination: "/offline.html" }]),
  ],
  headers: [
    { source: "/api/:path*", headers: [{ key: "Cache-Control", value: "private, no-store" }] },
    { source: "/dashboard", headers: [{ key: "Cache-Control", value: "private, no-store" }] },
    { source: "/:path*", headers: [
      { key: "X-Content-Type-Options", value: "nosniff" },
      { key: "Referrer-Policy", value: "no-referrer" },
      { key: "X-Frame-Options", value: "DENY" },
    ] },
  ],
};
