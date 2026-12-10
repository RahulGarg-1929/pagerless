import type { NextConfig } from "next";

// A fully static site: every incident and investigation is pre-rendered from
// public/data, so the demo runs anywhere for free and has no backend to attack.
const config: NextConfig = {
  output: "export",
  trailingSlash: true,
  images: { unoptimized: true },
};

export default config;
