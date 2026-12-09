import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/headers", () => ({ cookies: vi.fn(), headers: vi.fn() }));
vi.mock("next/navigation", () => ({ redirect: vi.fn() }));

import { signIn } from "@/app/actions";
import { admin, AdminError } from "@/lib/admin";
import type { Session } from "@/lib/session";

const session: Session = { token: "x".repeat(40), role: "operator", tenantId: null, kind: "credential", expiresAt: Date.now() + 60_000 };

describe("public demo guards", () => {
  const fetchSpy = vi.fn();
  beforeEach(() => {
    vi.stubGlobal("fetch", fetchSpy);
    vi.stubEnv("CONSOLE_PUBLIC_DEMO", "1");
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    fetchSpy.mockReset();
  });

  it.each([
    ["POST", "/admin/v1/credentials"],
    ["POST", "/admin/v1/tenants/00000000-0000-4000-8000-000000000001/keys"],
    ["PUT", "/admin/v1/tenants/00000000-0000-4000-8000-000000000001/budget"],
  ] as const)("refuses %s %s before any request leaves, even for an operator session", async (method, path) => {
    await expect(admin(method, path, {}, session)).rejects.toMatchObject({ status: 403 });
    await expect(admin(method, path, {}, session)).rejects.toBeInstanceOf(AdminError);
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("still allows reads", async () => {
    fetchSpy.mockResolvedValue(new Response(JSON.stringify({ role: "viewer" }), { status: 200 }));
    await expect(admin("GET", "/admin/v1/whoami", undefined, session)).resolves.toEqual({ role: "viewer" });
    expect(fetchSpy).toHaveBeenCalledTimes(1);
  });

  it("refuses credential sign-in without contacting the admin API", async () => {
    const form = new FormData();
    form.set("token", "y".repeat(40));
    const state = await signIn({ error: null }, form);
    expect(state.error).toMatch(/public demo/i);
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("does not interfere outside demo mode", async () => {
    vi.stubEnv("CONSOLE_PUBLIC_DEMO", "");
    fetchSpy.mockResolvedValue(new Response(null, { status: 204 }));
    await expect(admin("PUT", "/admin/v1/tenants/00000000-0000-4000-8000-000000000001/budget", {}, session)).resolves.toBeUndefined();
    expect(fetchSpy).toHaveBeenCalledTimes(1);
  });
});
