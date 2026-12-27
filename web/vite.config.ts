import { defineConfig, type Plugin } from "vite";
import react from "@vitejs/plugin-react";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

const WEB_ROOT = __dirname;
const OUT_DIR = path.resolve(WEB_ROOT, "../src/penna/web/static");

function collectWebSourceFiles(dir: string, out: string[]): void {
  if (!fs.existsSync(dir)) return;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      if (entry.name === "__tests__") continue;
      collectWebSourceFiles(full, out);
      continue;
    }
    if (!/\.(?:ts|tsx|css)$/.test(entry.name)) continue;
    if (/\.test\.(?:ts|tsx)$/.test(entry.name)) continue;
    out.push(path.relative(WEB_ROOT, full).split(path.sep).join("/"));
  }
}

function computeWebSourceHash(): string {
  const files: string[] = [];
  for (const rel of ["index.html", "package.json", "vite.config.ts"]) {
    if (fs.existsSync(path.join(WEB_ROOT, rel))) {
      files.push(rel);
    }
  }
  collectWebSourceFiles(path.join(WEB_ROOT, "src"), files);
  files.sort();
  const hasher = crypto.createHash("sha256");
  for (const rel of files) {
    const raw = fs.readFileSync(path.join(WEB_ROOT, rel));
    const normalized = Buffer.from(raw.toString("utf8").replace(/\r\n/g, "\n"), "utf8");
    hasher.update(Buffer.from(rel, "utf8"));
    hasher.update(Buffer.from([0]));
    hasher.update(normalized);
    hasher.update(Buffer.from([0]));
  }
  return hasher.digest("hex");
}

function webSourceHashPlugin(): Plugin {
  return {
    name: "penna-web-source-hash",
    closeBundle() {
      fs.mkdirSync(OUT_DIR, { recursive: true });
      const indexPath = path.join(OUT_DIR, "index.html");
      if (fs.existsSync(indexPath)) {
        const raw = fs.readFileSync(indexPath, "utf8");
        const normalized = raw.replace(/\r+\n/g, "\n").replace(/\r/g, "\n");
        if (normalized !== raw) fs.writeFileSync(indexPath, normalized, "utf8");
      }
      fs.writeFileSync(path.join(OUT_DIR, "build-hash.txt"), `${computeWebSourceHash()}\n`, "utf8");
    },
  };
}

export default defineConfig({
  plugins: [react(), webSourceHashPlugin()],
  resolve: {
    alias: {
      "@": path.resolve(WEB_ROOT, "src"),
    },
  },
  build: {
    outDir: OUT_DIR,
    emptyOutDir: true,
    sourcemap: false,
  },
  server: {
    host: "127.0.0.1",
    port: 5173,
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8765",
        changeOrigin: false,
      },
      "/ws": {
        target: "ws://127.0.0.1:8765",
        ws: true,
        changeOrigin: false,
      },
    },
  },
});
