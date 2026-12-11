import fs from "node:fs";
import path from "node:path";
import { defineConfig, loadEnv, type Plugin } from "vite";
import react from "@vitejs/plugin-react";
import { buildCloudflareHeadersFile } from "./src/utils/securityHeaders";

function cloudflareHeadersPlugin(
  apiBaseUrl: string,
  turnstileSiteKey: string,
  auth0Domain: string,
): Plugin {
  let outDir = "dist";
  return {
    name: "emit-cloudflare-headers",
    apply: "build",
    configResolved(config) {
      outDir = config.build.outDir;
    },
    writeBundle() {
      const content = buildCloudflareHeadersFile(apiBaseUrl, turnstileSiteKey, auth0Domain);
      fs.writeFileSync(path.resolve(outDir, "_headers"), content, "utf-8");
    },
  };
}

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), "");
  const proxyTarget = env.VITE_DEV_PROXY_TARGET?.trim() || "http://127.0.0.1:8000";
  const apiBaseUrl = env.VITE_API_BASE_URL ?? "";
  const turnstileSiteKey = env.VITE_TURNSTILE_SITE_KEY ?? "";
  const auth0Domain = env.VITE_AUTH0_DOMAIN ?? "";

  return {
    plugins: [react(), cloudflareHeadersPlugin(apiBaseUrl, turnstileSiteKey, auth0Domain)],
    server: {
      host: "127.0.0.1",
      port: 5173,
      strictPort: true,
      proxy: {
        "/health": {
          target: proxyTarget,
          changeOrigin: true,
        },
        "/api": {
          target: proxyTarget,
          changeOrigin: true,
        },
      },
    },
  };
});
