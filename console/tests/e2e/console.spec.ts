import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { OTHER_TENANT, SHOTS, signIn, TENANT, token } from "./helpers";

const TENANT_PAGES = ["", "/playground", "/models", "/routes", "/routes/support", "/decisions", "/shadow", "/usage", "/budgets", "/reliability", "/tenant", "/access", "/audit"];
const PLATFORM_PAGES = ["/tenants", "/evaluations", "/platform"];

async function accessible(page: Page, name: string) {
  const result = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21aa", "wcag22aa"]).analyze();
  const serious = result.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(serious.map((v) => `${name}: ${v.id} (${v.nodes.length}) ${v.nodes[0]?.target}`)).toEqual([]);
}

test.describe("operator", () => {
  test.beforeEach(async ({ page }) => signIn(page, "OPERATOR"));

  test("every page renders without errors, passes axe and is screenshotted", async ({ page }) => {
    const errors: string[] = [];
    page.on("pageerror", (e) => errors.push(e.message));
    for (const path of [...TENANT_PAGES.map((p) => `/t/${TENANT}${p}`), ...PLATFORM_PAGES]) {
      const response = await page.goto(path);
      expect(response?.status(), path).toBe(200);
      await expect(page.locator("h1").first()).toBeVisible();
      await accessible(page, path);
      const slug = path.replace(`/t/${TENANT}`, "tenant").replaceAll("/", "_") || "home";
      await page.screenshot({ path: `${SHOTS}/${slug}.png`, fullPage: true });
    }
    expect(errors).toEqual([]);
  });

  test("the credential never reaches the browser", async ({ page, context }) => {
    await page.goto(`/t/${TENANT}`);
    const cookie = (await context.cookies()).find((c) => c.name === "nx_session");
    expect(cookie?.httpOnly).toBe(true);
    expect(cookie?.sameSite).toBe("Strict");
    expect(cookie?.value).not.toContain(token("OPERATOR"));
    expect(await page.content()).not.toContain(token("OPERATOR"));
    const storage = await page.evaluate(() => JSON.stringify({ ...localStorage }) + JSON.stringify({ ...sessionStorage }) + document.cookie);
    expect(storage).not.toContain(token("OPERATOR"));
    expect(storage).not.toContain("nx_session");
  });

  test("a decision with exclusions shows the constraint funnel", async ({ page }) => {
    await page.goto(`/t/${TENANT}/decisions?reason=cheapest`);
    await page.locator("tbody a").first().click();
    await expect(page.getByRole("table").first()).toContainText("demo/premium-us");
    await expect(page.getByRole("table").first()).toContainText("Tenant region");
    await page.screenshot({ path: `${SHOTS}/funnel.png`, fullPage: true });
  });

  test("the gate refuses a regressing version through the console", async ({ page }) => {
    await page.goto(`/t/${TENANT}/routes/support`);
    await page.getByLabel("Version").selectOption("3");
    const run = page.getByLabel("Evaluation run");
    const value = await run.locator("option", { hasText: "demo-support-v3" }).first().getAttribute("value");
    await run.selectOption(value!);
    await page.getByRole("button", { name: "Activate", exact: true }).click();
    await expect(page.getByRole("status").filter({ hasText: "regression" })).toBeVisible();
    await expect(page.locator("section", { has: page.getByRole("heading", { name: "Version 2" }) })).toContainText("Live");
  });

  test("the playground streams through the gateway and links the decision", async ({ page }) => {
    await page.goto(`/t/${TENANT}/playground`);
    await page.getByLabel("Model or route").selectOption("support");
    await page.getByRole("button", { name: "Send request" }).click();
    await expect(page.locator("output")).toContainText("tok0", { timeout: 10_000 }).catch(async (e) => {
      console.log("playground alert:", await page.locator("[role=alert]").allTextContents());
      throw e;
    });
    await expect(page.getByRole("link", { name: "Why this model" })).toBeVisible();
    await page.screenshot({ path: `${SHOTS}/playground-streamed.png`, fullPage: true });
  });

  test("dark theme and mobile layout", async ({ page }) => {
    await page.goto(`/t/${TENANT}`);
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
    await expect(page.getByRole("radio", { name: "Dark theme" })).toHaveAttribute("aria-checked", "true");
    // The switch applies at once (no reload) and persists across navigation.
    await page.getByRole("radio", { name: "Dark theme" }).click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
    await expect(page.getByRole("radio", { name: "Dark theme" })).toHaveAttribute("aria-checked", "true");
    for (const path of ["", "/decisions", "/budgets"]) {
      await page.goto(`/t/${TENANT}${path}`);
      await accessible(page, `dark ${path}`);
      await page.screenshot({ path: `${SHOTS}/dark${path.replace("/", "_") || "_overview"}.png`, fullPage: true });
    }
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`/t/${TENANT}/decisions`);
    await page.screenshot({ path: `${SHOTS}/mobile_decisions.png`, fullPage: true });
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
    await page.getByRole("radio", { name: "System theme" }).click();
    await expect(page.locator("html")).not.toHaveAttribute("data-theme", /.+/);
    // In System mode the page follows the operating system's scheme.
    await page.emulateMedia({ colorScheme: "dark" });
    const bg = await page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue("--paper").trim());
    expect(bg).toBe("#0d1117");
  });
});

test.describe("tenant roles", () => {
  test("a tenant admin is confined to its tenant", async ({ page }) => {
    await signIn(page, "TENANT_ADMIN");
    await expect(page).toHaveURL(new RegExp(`/t/${TENANT}`));
    await expect(page.getByRole("link", { name: "Tenants" })).toHaveCount(0);
    await page.goto(`/t/${OTHER_TENANT}/decisions`);
    await expect(page.getByText("Could not load decisions")).toBeVisible();
    await expect(page.getByText("403")).toBeVisible();
    await page.goto("/platform");
    await expect(page).toHaveURL(new RegExp(`/t/${TENANT}`));
  });

  test("a viewer reads but cannot change anything", async ({ page }) => {
    await signIn(page, "VIEWER");
    await page.goto(`/t/${TENANT}/routes/support`);
    await expect(page.getByText("Viewers cannot activate routes.")).toBeVisible();
    await expect(page.getByRole("button", { name: "Activate" })).toHaveCount(0);
    await page.goto(`/t/${TENANT}/access`);
    await expect(page.getByRole("button", { name: "Revoke" })).toHaveCount(0);
    const refused = await page.request.post("/api/playground", {
      headers: { origin: new URL(page.url()).origin },
      data: { tenant: TENANT, model: "support", prompt: "x" },
    });
    expect(refused.status()).toBe(403);
  });

  test("sign-in rejects a bad credential and pages need a session", async ({ page }) => {
    await page.goto(`/t/${TENANT}`);
    await expect(page).toHaveURL(/\/login/);
    await page.getByLabel("Admin credential").fill("nx_admin_not-a-real-credential");
    await page.getByRole("button", { name: "Sign in" }).click();
    await expect(page.locator("#token-error")).toContainText("not accepted");
  });

  test("the playground refuses cross-origin posts", async ({ page }) => {
    await signIn(page, "OPERATOR");
    const r = await page.request.post("/api/playground", {
      headers: { origin: "http://evil.example" },
      data: { tenant: TENANT, model: "support", prompt: "x" },
    });
    expect(r.status()).toBe(403);
  });
});

test.describe("robustness", () => {
  test("every registered experiment run opens, including minimal reports", async ({ page }) => {
    await signIn(page, "OPERATOR");
    await page.goto("/evaluations");
    const hrefs = await page.locator("tbody a").evaluateAll((as) => as.map((a) => (a as HTMLAnchorElement).getAttribute("href")!));
    expect(hrefs.length).toBeGreaterThan(0);
    for (const href of hrefs) {
      const response = await page.goto(href);
      expect(response?.status(), href).toBe(200);
      await expect(page.getByText("This page could not be shown"), href).toHaveCount(0);
    }
  });

  test("unknown pages get the console's not-found page", async ({ page }) => {
    await signIn(page, "OPERATOR");
    const response = await page.goto(`/t/${TENANT}/no-such-page`);
    expect(response?.status()).toBe(404);
    await expect(page.getByRole("heading", { name: "Page not found" })).toBeVisible();
  });
});

test("on a phone the navigation folds behind a menu button", async ({ page }) => {
  await signIn(page, "OPERATOR");
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(`/t/${TENANT}`);
  const menu = page.getByRole("button", { name: /Menu/ });
  const nav = page.getByRole("navigation", { name: "Console" });
  await expect(menu).toHaveAttribute("aria-expanded", "false");
  await expect(nav).toBeHidden();
  // Nothing pushes the page wider than the phone: wide tables scroll inside their panel.
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(overflow).toBeLessThanOrEqual(0);
  await menu.click();
  await expect(menu).toHaveAttribute("aria-expanded", "true");
  await nav.getByRole("link", { name: "Decisions" }).click();
  await expect(page).toHaveURL(/\/decisions$/);
  await expect(nav).toBeHidden();
});
