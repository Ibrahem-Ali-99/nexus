/** Capture Loom evidence from the static showcase preview (no credentials). */
import { chromium } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const repo = path.join(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const out = path.join(repo, "docs", "evidence", "portfolio-loom", "screenshots");
const base = process.env.SHOWCASE_BASE ?? "http://127.0.0.1:4321/nexus";
const origin = new URL(base).origin;
const tenant = "3c1f44db-2deb-436d-8788-996007a8fe53";

const shots = [
  ["nexus-overview-dark.png", `/t/${tenant}/`],
  ["nexus-overview-light.png", `/t/${tenant}/`],
  ["nexus-route-support.png", `/t/${tenant}/routes/support/`],
  ["nexus-decision-funnel.png", `/t/${tenant}/decisions/02656d3d-4c28-5378-980b-b111bdad7ef3/`],
  ["nexus-reliability.png", `/t/${tenant}/reliability/`],
  ["nexus-budgets.png", `/t/${tenant}/budgets/`],
  ["nexus-evaluations.png", `/evaluations/eval-demo-support-v3-20261209t165053z-59172b04/`],
];

const axeRoutes = [
  `/t/${tenant}/`,
  `/t/${tenant}/routes/support/`,
  `/t/${tenant}/decisions/02656d3d-4c28-5378-980b-b111bdad7ef3/`,
  `/t/${tenant}/decisions/`,
  `/t/${tenant}/usage/`,
  `/t/${tenant}/models/`,
  `/t/${tenant}/playground/`,
  `/t/${tenant}/shadow/`,
  `/t/${tenant}/access/`,
  `/t/${tenant}/audit/`,
  `/t/${tenant}/reliability/`,
  `/t/${tenant}/budgets/`,
  `/tenants/`,
  `/platform/`,
  `/evaluations/eval-demo-support-v3-20261209t165053z-59172b04/`,
];

async function axe(page, name) {
  const result = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa"]).analyze();
  const serious = result.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  if (serious.length) {
    throw new Error(`${name}: ${serious.map((v) => v.id).join(", ")}`);
  }
}

async function visit(page, route) {
  const url = `${base}${route}`;
  const response = await page.goto(url);
  if (!response || response.status() !== 200) throw new Error(`${url} → ${response?.status()}`);
  await page.locator("h1").first().waitFor({ state: "visible" });
}

fs.mkdirSync(out, { recursive: true });
const browser = await chromium.launch();
const errors = [];

for (const theme of ["dark", "light"]) {
  const context = await browser.newContext({ viewport: { width: 1920, height: 1080 } });
  await context.addCookies([{ name: "nx_theme", value: theme, url: origin + "/" }]);
  const page = await context.newPage();
  page.on("pageerror", (e) => errors.push(e.message));
  for (const route of axeRoutes) {
    await visit(page, route);
    await axe(page, `${theme} ${route}`);
  }
  for (const [file, route] of shots) {
    if (theme === "dark" && file === "nexus-overview-light.png") continue;
    if (theme === "light" && file === "nexus-overview-dark.png") continue;
    await visit(page, route);
    await page.screenshot({ path: path.join(out, file), fullPage: true });
  }
  await context.close();
}

await browser.close();
if (errors.length) throw new Error(errors.join("; "));
console.log(`screenshots in ${out}; axe ok on ${axeRoutes.length * 2} route-theme pairs`);