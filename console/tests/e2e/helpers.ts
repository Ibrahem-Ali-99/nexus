import { expect, type Page } from "@playwright/test";

export const TENANT = process.env.E2E_TENANT ?? "";
export const OTHER_TENANT = process.env.E2E_OTHER_TENANT ?? "00000000-0000-4000-8000-000000000001";
export const SHOTS = process.env.E2E_SHOTS ?? "test-results/shots";

export function token(role: "OPERATOR" | "TENANT_ADMIN" | "VIEWER"): string {
  const value = process.env[`E2E_${role}_TOKEN`];
  if (!value) throw new Error(`E2E_${role}_TOKEN is not set`);
  return value;
}

export async function signIn(page: Page, role: "OPERATOR" | "TENANT_ADMIN" | "VIEWER") {
  await page.goto("/login");
  await page.getByLabel("Admin credential").fill(token(role));
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).not.toHaveURL(/\/login/);
}
