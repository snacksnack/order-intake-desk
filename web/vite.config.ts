// Review screen build (RC1-760, ADR 0026). The output is served by FastAPI from the API's own origin.
import { cpSync, mkdirSync, readdirSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import react from "@vitejs/plugin-react";
import type { Plugin } from "vite";
import { defineConfig } from "vitest/config";

const pdfjs = resolve(__dirname, "node_modules/pdfjs-dist");
const pdfjsVersion: string = JSON.parse(readFileSync(resolve(pdfjs, "package.json"), "utf8")).version;
// pdf.js fetches standard fonts from `${standardFontDataUrl}${file}` and requires the trailing slash. The folder is
// versioned, so the server's year-long cache stays correct across pdf.js upgrades.
export const FONT_PREFIX = `/assets/pdfjs-${pdfjsVersion}/`;

function standardFonts(): Plugin {
  const dir = resolve(pdfjs, "standard_fonts");
  return {
    name: "harbor-pdfjs-standard-fonts",
    apply: "build",
    writeBundle(options) {
      const out = resolve(options.dir ?? "dist", "assets", `pdfjs-${pdfjsVersion}`);
      mkdirSync(out, { recursive: true });
      for (const f of readdirSync(dir)) cpSync(resolve(dir, f), resolve(out, f));
    },
  };
}

export default defineConfig({
  plugins: [react(), standardFonts()],
  define: { __PDFJS_FONT_PREFIX__: JSON.stringify(FONT_PREFIX) },
  build: { sourcemap: false, assetsInlineLimit: 0, target: "es2023" },
  server: {
    // Dev only, with HARBOR_PUBLIC_ORIGIN=http://localhost:5173 and dev-local auth (README).
    proxy: { "/api": "http://127.0.0.1:8001", "/auth": "http://127.0.0.1:8001" },
  },
  test: {
    environment: "jsdom",
    setupFiles: ["src/test/setup.ts"],
    include: ["src/**/*.test.{ts,tsx}"],
  },
});
