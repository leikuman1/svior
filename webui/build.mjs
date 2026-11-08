// Build: bundle TS and copy static assets into the Python package's static dir.
import { build } from "esbuild";
import { mkdirSync, copyFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = dirname(fileURLToPath(import.meta.url));
const out = join(root, "..", "svior", "web", "static");

mkdirSync(out, { recursive: true });
await build({
  entryPoints: [join(root, "src", "main.ts")],
  bundle: true,
  minify: true,
  outfile: join(out, "app.js"),
  charset: "utf8",
});
copyFileSync(join(root, "index.html"), join(out, "index.html"));
copyFileSync(join(root, "styles.css"), join(out, "styles.css"));
console.log("built svior/web/static");
