// The demo website (D75): static files that play recorded runs. `ghost ui`'s own build is
// ../vite.config.ts and is not touched by this one.
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";

const here = (path) => fileURLToPath(new URL(path, import.meta.url));
// tests build from made-up recordings of their own
const recordings = process.env.GHOST_DEMO_RECORDINGS || here("./recordings");

/** `virtual:recordings`: the recordings that exist. A missing one is left out; none is an error. */
const loadRecordings = {
  name: "ghost-recordings",
  resolveId: (id) => (id === "virtual:recordings" ? "\0recordings" : null),
  load(id) {
    if (id !== "\0recordings") return null;
    const files = existsSync(recordings) ? readdirSync(recordings).filter((f) => /^task[1-4]\.json$/.test(f)) : [];
    if (files.length === 0) {
      this.error(
        `The demo has no recording: ${recordings} holds no task1.json to task4.json. ` +
          "Make them with tools/demo/record.py.",
      );
    }
    const all = files.sort().map((f) => JSON.parse(readFileSync(join(recordings, f), "utf8")));
    return `export default ${JSON.stringify(all)};`;
  },
};

export default defineConfig({
  root: here("."),
  plugins: [loadRecordings],
  build: {
    outDir: here("../demo-dist"),
    emptyOutDir: true,
    sourcemap: false,
    assetsInlineLimit: 0, // nothing inline: the CSP forbids it
    modulePreload: { polyfill: false }, // the polyfill would fetch()
  },
});
