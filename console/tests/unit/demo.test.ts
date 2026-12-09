import { afterEach, describe, expect, it, vi } from "vitest";
import {
  allowPageView,
  clientAddress,
  demoConfig,
  Gate,
  publicDemo,
  WindowLimiter,
} from "@/lib/demo";

describe("public demo configuration", () => {
  afterEach(() => vi.unstubAllEnvs());

  it("is off unless explicitly enabled", () => {
    vi.stubEnv("CONSOLE_PUBLIC_DEMO", "");
    expect(publicDemo()).toBe(false);
    vi.stubEnv("CONSOLE_PUBLIC_DEMO", "true");
    expect(publicDemo()).toBe(false);
    vi.stubEnv("CONSOLE_PUBLIC_DEMO", "1");
    expect(publicDemo()).toBe(true);
  });

  it("fails closed without a viewer token or an approved model list", () => {
    expect(() => demoConfig({})).toThrow();
    expect(() =>
      demoConfig({ CONSOLE_DEMO_VIEWER_TOKEN: "x".repeat(40) }),
    ).toThrow();
    expect(() =>
      demoConfig({
        CONSOLE_DEMO_VIEWER_TOKEN: "x".repeat(40),
        CONSOLE_DEMO_MODELS: " , ",
      }),
    ).toThrow();
    expect(() =>
      demoConfig({
        CONSOLE_DEMO_VIEWER_TOKEN: "x".repeat(40),
        CONSOLE_DEMO_MODELS: "ok,bad model",
      }),
    ).toThrow();
    const config = demoConfig({
      CONSOLE_DEMO_VIEWER_TOKEN: "x".repeat(40),
      CONSOLE_DEMO_MODELS: "support, demo/fast-eu",
    });
    expect([...config.models]).toEqual(["support", "demo/fast-eu"]);
    expect(config.maxTokens).toBeLessThanOrEqual(128);
  });
});

describe("client address", () => {
  it("takes the entry the proxy appended, not a spoofed first one", () => {
    expect(
      clientAddress(new Headers({ "x-forwarded-for": "1.2.3.4, 203.0.113.9" })),
    ).toBe("203.0.113.9");
    expect(
      clientAddress(new Headers({ "x-forwarded-for": "203.0.113.9" })),
    ).toBe("203.0.113.9");
    expect(clientAddress(new Headers())).toBe("direct");
  });
  it("keys IPv6 clients by their /64, so rotating addresses in it does not help", () => {
    const a = clientAddress(
      new Headers({ "x-forwarded-for": "2001:db8:1:2:aaaa::1" }),
    );
    const b = clientAddress(
      new Headers({ "x-forwarded-for": "2001:0db8:0001:0002:ffff:1:2:3" }),
    );
    expect(a).toBe("2001:db8:1:2::/64");
    expect(b).toBe(a);
    expect(
      clientAddress(new Headers({ "x-forwarded-for": "2001:db8:1:3::1" })),
    ).not.toBe(a);
  });
});

describe("window limiter", () => {
  it("limits each key and the total, and resets per window", () => {
    const limiter = new WindowLimiter(2, 3, 1000);
    expect(limiter.take("a", 0)).toBe(true);
    expect(limiter.take("a", 1)).toBe(true);
    expect(limiter.take("a", 2)).toBe(false); // per-key
    expect(limiter.take("b", 3)).toBe(true);
    expect(limiter.take("c", 4)).toBe(false); // total
    expect(limiter.take("a", 1001)).toBe(true); // new window
  });

  it("refuses new keys when its table is full of live entries", () => {
    const limiter = new WindowLimiter(5, 100, 1000, 2);
    expect(limiter.take("a", 0)).toBe(true);
    expect(limiter.take("b", 0)).toBe(true);
    expect(limiter.take("c", 10)).toBe(false);
    expect(limiter.take("c", 1500)).toBe(true); // expired entries are swept
  });
});

describe("concurrency gate", () => {
  it("admits up to its limit and frees on leave", () => {
    const gate = new Gate(1);
    expect(gate.enter()).toBe(true);
    expect(gate.enter()).toBe(false);
    gate.leave();
    expect(gate.enter()).toBe(true);
  });
});

describe("page view limit", () => {
  const h = (ip: string) => new Headers({ "x-forwarded-for": ip });
  it("lets normal browsing through and stops a flood from one visitor only", () => {
    const limiter = new WindowLimiter(180, 6000, 60_000);
    for (let i = 0; i < 180; i++)
      expect(
        allowPageView("/t/x/decisions", h("203.0.113.9"), limiter, 0),
      ).toBe(true);
    expect(allowPageView("/t/x/decisions", h("203.0.113.9"), limiter, 1)).toBe(
      false,
    );
    expect(allowPageView("/t/x", h("198.51.100.7"), limiter, 1)).toBe(true);
    expect(allowPageView("/t/x", h("203.0.113.9"), limiter, 60_000)).toBe(true); // next window
  });
  it("leaves the playground to its own limiter", () => {
    const limiter = new WindowLimiter(0, 0, 60_000);
    expect(allowPageView("/api/playground", h("203.0.113.9"), limiter, 0)).toBe(
      true,
    );
    expect(allowPageView("/login", h("203.0.113.9"), limiter, 0)).toBe(false);
  });
});
