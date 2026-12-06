import { copyFileSync, mkdirSync } from "node:fs";

const output = ".vercel-static";
mkdirSync(output, { recursive: true });
for (const [source, target] of [
  ["home.html", "index.html"],
  ["offline.html", "offline.html"],
  ["app.js", "app.js"],
  ["sample-classification.csv", "sample-classification.csv"],
  ["style.css", "style.css"],
]) {
  copyFileSync(`web/${source}`, `${output}/${target}`);
}
