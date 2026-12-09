import { describe, expect, it } from "vitest";
import { isAllowed } from "@/lib/paths";

const T = "10e6e280-179d-4fd1-a07e-f4da399e119d";

describe("admin path allow-list", () => {
  it("allows the console's reads and writes", () => {
    expect(isAllowed("GET", `/admin/v1/tenants/${T}/decisions?limit=50`)).toBe(true);
    expect(isAllowed("GET", `/admin/v1/tenants/${T}/routes/support`)).toBe(true);
    expect(isAllowed("GET", "/admin/v1/evaluations/runs/eval-demo-support-v1-20261209t092307z-e6c120cb")).toBe(true);
    expect(isAllowed("POST", `/admin/v1/tenants/${T}/routes/support/activate`)).toBe(true);
    expect(isAllowed("PUT", `/admin/v1/tenants/${T}/budget`)).toBe(true);
  });
  it("refuses everything else", () => {
    expect(isAllowed("POST", "/admin/v1/tenants")).toBe(false); // tenant creation is not a console action
    expect(isAllowed("POST", `/admin/v1/tenants/${T}/delete`)).toBe(false);
    expect(isAllowed("PUT", `/admin/v1/tenants/${T}/policy`)).toBe(false);
    expect(isAllowed("DELETE", `/admin/v1/tenants/${T}/shadow-policies/x`)).toBe(false);
    expect(isAllowed("GET", "/metrics")).toBe(false);
    expect(isAllowed("GET", `/admin/v1/tenants/${T}/routes/../../config`)).toBe(false);
    expect(isAllowed("GET", "/admin/v1/tenants/not-a-uuid/decisions")).toBe(false);
    expect(isAllowed("GET", `//evil.example/admin/v1/whoami`)).toBe(false);
  });
});

describe("synthetic tenant marker", async () => {
  const { isSynthetic } = await import("@/lib/nav");
  it("matches demo tenants only", () => {
    expect(isSynthetic("demo-synthetic")).toBe(true);
    expect(isSynthetic("demo")).toBe(true);
    expect(isSynthetic("demographics-inc")).toBe(false);
    expect(isSynthetic("acme")).toBe(false);
    expect(isSynthetic(undefined)).toBe(false);
  });
});
