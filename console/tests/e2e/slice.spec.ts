import { expect, test } from "@playwright/test";
import { SHOTS, signIn, TENANT } from "./helpers";

test("operator sees the demo overview, decisions and a decision's funnel", async ({ page }) => {
  await signIn(page, "OPERATOR");
  await page.goto(`/t/${TENANT}`);
  await expect(page.getByRole("heading", { name: "Overview" })).toBeVisible();
  await expect(page.getByText("Demo workspace").first()).toBeVisible();
  await page.screenshot({ path: `${SHOTS}/overview.png`, fullPage: true });
  await page.goto(`/t/${TENANT}/decisions`);
  await page.screenshot({ path: `${SHOTS}/decisions.png`, fullPage: true });
  await page.locator("tbody a").first().click();
  await expect(page.getByRole("heading", { name: "Why this model" })).toBeVisible();
  await page.screenshot({ path: `${SHOTS}/decision.png`, fullPage: true });
});
