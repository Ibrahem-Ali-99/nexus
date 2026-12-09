// Renders before/after comparison images of the console redesign with Playwright's Chromium.
// Usage: node scripts/before-after.mjs <before-dir> <after-dir> <out-dir>
import { chromium } from "@playwright/test";
import { mkdirSync, readFileSync } from "node:fs";
import { join } from "node:path";

const [before, after, out] = process.argv.slice(2);
if (!before || !after || !out) {
  console.error("usage: node scripts/before-after.mjs <before-dir> <after-dir> <out-dir>");
  process.exit(2);
}
const PAGES = [
  "overview/overview.png",
  "overview/overview-dark.png",
  "decisions/decision-funnel.png",
  "evaluate/experiment-run.png",
  "routing/route-support.png",
  "spend/budgets.png",
  "operate/reliability.png",
  "access-control/sign-in.png",
  "overview/overview-mobile.png",
];
const uri = (p) => `data:image/png;base64,${readFileSync(p).toString("base64")}`;
mkdirSync(out, { recursive: true });
const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 2000, height: 900 } });
for (const rel of PAGES) {
  const mobile = rel.includes("mobile");
  await page.setContent(`<!doctype html><body style="margin:0;font:600 22px system-ui;background:#e9ecf1;color:#101828">
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:24px;padding:24px;align-items:start;${mobile ? "width:900px" : ""}">
      <figure style="margin:0"><figcaption style="margin-bottom:10px">Before</figcaption><img src="${uri(join(before, rel))}" style="width:100%;border:1px solid #cbd2dc"></figure>
      <figure style="margin:0"><figcaption style="margin-bottom:10px">After</figcaption><img src="${uri(join(after, rel))}" style="width:100%;border:1px solid #cbd2dc"></figure>
    </div></body>`);
  await page.waitForLoadState("load");
  await page.screenshot({ path: join(out, rel.replace("/", "--")), fullPage: true });
}
await browser.close();
console.log(`${PAGES.length} comparisons written to ${out}`);
