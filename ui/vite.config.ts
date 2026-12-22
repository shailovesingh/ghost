import { defineConfig } from "vite";

// The built page is committed in ../src/ghost/api/static/ so that running Ghost never needs
// Node. A test (tests/test_ui_source.py) checks that the committed files match a fresh build.
export default defineConfig({
  build: {
    outDir: "../src/ghost/api/static",
    emptyOutDir: true,
    sourcemap: false,
    assetsInlineLimit: 0, // nothing inline: the page's CSP forbids inline script
  },
});
