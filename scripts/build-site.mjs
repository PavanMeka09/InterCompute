import { copyFileSync, mkdirSync } from "node:fs";

const output = ".vercel-static";
mkdirSync(output, { recursive: true });
for (const [source, target] of [
  ["home.html", "index.html"],
  ["offline.html", "offline.html"],
  ["app.js", "app.js"],
  ["blender-smoke.png", "blender-smoke.png"],
  ["favicon.svg", "favicon.svg"],
  ["sample-classification.csv", "sample-classification.csv"],
  ["style.css", "style.css"],
]) {
  copyFileSync(`web/${source}`, `${output}/${target}`);
}
