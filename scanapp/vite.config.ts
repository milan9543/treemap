import { svelte } from "@sveltejs/vite-plugin-svelte";
import { execSync } from "node:child_process";
import { defineConfig } from "vite";

// Which build this is, shown on the page so a phone shows whether it has the latest: the
// commit (Cloudflare Pages names it; locally git does) and the day it was built.
function commit(): string {
  if (process.env.CF_PAGES_COMMIT_SHA) return process.env.CF_PAGES_COMMIT_SHA.slice(0, 7);
  try {
    const sha = execSync("git rev-parse --short HEAD").toString().trim();
    const dirty = execSync("git status --porcelain -- .").toString().trim() !== "";
    return dirty ? `${sha}+` : sha; // +: with changes not yet committed
  } catch {
    return "dev";
  }
}
const VERSION = `${commit()} · ${new Date().toISOString().slice(0, 10)}`;

// The scan page. `npm run build` writes dist/, which Cloudflare Pages serves over HTTPS.
// `npm run dev` serves it on http://localhost:5173, an origin `treemap serve` allows by
// default; open it with ?server=http://127.0.0.1:8765.
export default defineConfig({
  plugins: [svelte()],
  define: { __APP_VERSION__: JSON.stringify(VERSION) },
  server: { port: 5173, strictPort: true },
  worker: { format: "es" },
});
