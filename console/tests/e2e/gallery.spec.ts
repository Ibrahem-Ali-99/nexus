import { mkdirSync } from "node:fs";
import { test, type Page } from "@playwright/test";
import { OTHER_TENANT, signIn, TENANT } from "./helpers";

/** Evidence screenshots by module (docs/evidence/screenshots). Runs only when E2E_GALLERY is set. */
const OUT = process.env.E2E_GALLERY ?? "";
test.skip(!OUT, "set E2E_GALLERY to a directory to capture the screenshot gallery");

const PAGES: [module: string, name: string, path: string][] = [
  ["overview", "overview", ""],
  ["playground", "playground", "/playground"],
  ["routing", "models", "/models"],
  ["routing", "routes", "/routes"],
  ["routing", "route-support", "/routes/support"],
  ["routing", "shadow", "/shadow"],
  ["decisions", "decisions", "/decisions"],
  ["spend", "usage", "/usage"],
  ["spend", "budgets", "/budgets"],
  ["operate", "reliability", "/reliability"],
  ["govern", "tenant", "/tenant"],
  ["govern", "access", "/access"],
  ["govern", "audit", "/audit"],
];
const PLATFORM: [string, string, string][] = [
  ["govern", "tenants", "/tenants"],
  ["evaluate", "experiments", "/evaluations"],
  ["operate", "platform", "/platform"],
];

async function shot(page: Page, module: string, name: string) {
  mkdirSync(`${OUT}/${module}`, { recursive: true });
  await page.waitForLoadState("networkidle");
  await page.screenshot({ path: `${OUT}/${module}/${name}.png`, fullPage: true });
}

async function theme(page: Page, value: "light" | "dark") {
  await page.context().addCookies([{ name: "nx_theme", value, url: new URL(page.url()).origin }]);
}

test("gallery", async ({ page }) => {
  test.setTimeout(300_000);
  await page.goto("/login");
  await shot(page, "access-control", "sign-in");
  await signIn(page, "OPERATOR");
  for (const mode of ["light", "dark"] as const) {
    await theme(page, mode);
    const suffix = mode === "dark" ? "-dark" : "";
    for (const [m, n, p] of PAGES) {
      await page.goto(`/t/${TENANT}${p}`);
      await shot(page, m, n + suffix);
    }
    for (const [m, n, p] of PLATFORM) {
      await page.goto(p);
      await shot(page, m, n + suffix);
    }
    await page.goto(`/t/${TENANT}/decisions?reason=cheapest`);
    await page.locator("tbody a").first().click();
    await shot(page, "decisions", `decision-funnel${suffix}`);
    const run = await page.goto("/evaluations");
    if (run?.ok()) {
      await page.locator("tbody a").first().click();
      await shot(page, "evaluate", `experiment-run${suffix}`);
    }
  }
  await theme(page, "light");
  await page.goto(`/t/${OTHER_TENANT}/decisions`);
  await shot(page, "states", "empty-tenant-decisions");
  await page.goto(`/t/${TENANT}/no-such-page`);
  await shot(page, "states", "not-found");
  await page.setViewportSize({ width: 390, height: 844 });
  for (const [m, n, p] of PAGES.filter((_, i) => [0, 1, 6, 8].includes(i))) {
    await page.goto(`/t/${TENANT}${p}`);
    await shot(page, m, `${n}-mobile`);
  }
});

test("role views", async ({ page }) => {
  await signIn(page, "VIEWER");
  await page.goto(`/t/${TENANT}/routes/support`);
  await shot(page, "access-control", "viewer-route-read-only");
  await page.context().clearCookies();
  await signIn(page, "TENANT_ADMIN");
  await page.goto(`/t/${OTHER_TENANT}/decisions`);
  await shot(page, "access-control", "tenant-admin-other-tenant-refused");
});
