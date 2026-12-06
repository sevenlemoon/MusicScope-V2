import path from "node:path";
import type { NextConfig } from "next";
import { PHASE_DEVELOPMENT_SERVER } from "next/constants";

const nextConfig: NextConfig = {
  output: "standalone",
  poweredByHeader: false,
  turbopack: { root: process.cwd() },
  images: {
    remotePatterns: [
      { protocol: "https", hostname: "**.music.126.net", pathname: "/**" },
      { protocol: "http", hostname: "**.music.126.net", pathname: "/**" },
    ],
  },
};

export default function config(phase: string): NextConfig {
  if (phase !== PHASE_DEVELOPMENT_SERVER || process.env.MUSICSCOPE_DEFENSE !== "1") return nextConfig;

  const webRoot = process.cwd();
  const scripts = path.resolve(webRoot, "../../scripts");
  return {
    ...nextConfig,
    output: undefined,
    devIndicators: false,
    webpack(config) {
      config.module.rules.push({
        test: /\.tsx$/,
        exclude: /\.test\.tsx$/,
        include: [path.join(webRoot, "app"), path.join(webRoot, "components")],
        enforce: "pre",
        use: {
          loader: path.join(scripts, "defense-source-loader.cjs"),
          options: { webRoot, pickerScript: path.join(scripts, "defense-picker.js") },
        },
      });
      return config;
    },
  };
}
