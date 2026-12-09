import "server-only";

/** Public demonstration mode (F4). One console process serves anonymous visitors a read-only
 * view of a synthetic tenant through a server-held viewer credential; it never accepts a pasted
 * credential and never sends a write to the admin API. Private administration runs as a separate
 * console process without this mode, reachable only over a private connection. */

export const DEMO_SESSION_KIND = "public_demo";
export const DEMO_SESSION_MINUTES = 60;

export function publicDemo(): boolean {
  return process.env.CONSOLE_PUBLIC_DEMO === "1";
}

export type DemoConfig = {
  viewerToken: string;
  /** Models and routes the public playground may name; anything else is refused. */
  models: ReadonlySet<string>;
  maxTokens: number;
  maxPrompt: number;
};

const NAME = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$/;

/** Reads and validates the demo settings; throws on a misconfiguration (fail closed). */
export function demoConfig(
  env: Record<string, string | undefined> = process.env,
): DemoConfig {
  const viewerToken = env.CONSOLE_DEMO_VIEWER_TOKEN ?? "";
  if (viewerToken.length < 16 || viewerToken.length > 512)
    throw new Error("CONSOLE_DEMO_VIEWER_TOKEN is not set");
  const models = (env.CONSOLE_DEMO_MODELS ?? "")
    .split(",")
    .map((m) => m.trim())
    .filter(Boolean);
  if (models.length === 0 || !models.every((m) => NAME.test(m)))
    throw new Error("CONSOLE_DEMO_MODELS must list the approved mock models");
  return {
    viewerToken,
    models: new Set(models),
    maxTokens: 128,
    maxPrompt: 1000,
  };
}

/** The visitor's address as the reverse proxy saw it. Caddy, with no trusted proxies configured,
 * replaces any client-supplied X-Forwarded-For with the connection's address, so the last entry
 * is the one it wrote. Without the header (direct access on the private network) all requests
 * share one bucket, which errs towards refusing. */
export function clientAddress(headers: Headers): string {
  const forwarded = headers.get("x-forwarded-for");
  if (!forwarded) return "direct";
  const parts = forwarded
    .split(",")
    .map((p) => p.trim())
    .filter(Boolean);
  const address = parts.at(-1)?.slice(0, 64) ?? "direct";
  return ipv6Prefix(address) ?? address;
}

/** IPv6 clients are keyed by their /64: one subscriber usually holds a whole /64, so per-address
 * keys would let one visitor rotate through billions of buckets. */
function ipv6Prefix(address: string): string | null {
  if (!address.includes(":")) return null;
  const [head, tail] = address.split("::");
  const left = head ? head.split(":") : [];
  const right = tail ? tail.split(":") : [];
  const groups =
    tail === undefined
      ? left
      : [...left, ...Array(8 - left.length - right.length).fill("0"), ...right];
  if (groups.length !== 8) return null;
  return `${groups
    .slice(0, 4)
    .map((g) => g.toLowerCase().replace(/^0+(?=.)/, ""))
    .join(":")}::/64`;
}

/** Fixed-window counter per key plus a global ceiling, in process memory. One console replica
 * serves the public demo, so in-process state is exact; the gateway's tenant limits (Valkey)
 * remain the shared backstop. */
export class WindowLimiter {
  private readonly hits = new Map<string, { start: number; count: number }>();
  private global = { start: 0, count: 0 };

  constructor(
    private readonly perKey: number,
    private readonly total: number,
    private readonly windowMs: number,
    private readonly maxKeys = 10_000,
  ) {}

  /** True if the call is allowed (and counted); false if a limit is reached. */
  take(key: string, now = Date.now()): boolean {
    if (now - this.global.start >= this.windowMs)
      this.global = { start: now, count: 0 };
    if (this.global.count >= this.total) return false;
    let entry = this.hits.get(key);
    if (!entry || now - entry.start >= this.windowMs) {
      if (!entry && this.hits.size >= this.maxKeys) this.sweep(now);
      if (!entry && this.hits.size >= this.maxKeys) return false; // table full: refuse new keys
      entry = { start: now, count: 0 };
      this.hits.set(key, entry);
    }
    if (entry.count >= this.perKey) return false;
    entry.count += 1;
    this.global.count += 1;
    return true;
  }

  private sweep(now: number): void {
    for (const [key, entry] of this.hits)
      if (now - entry.start >= this.windowMs) this.hits.delete(key);
  }
}

/** Bounds requests in flight at once. */
export class Gate {
  private active = 0;
  constructor(private readonly limit: number) {}
  enter(): boolean {
    if (this.active >= this.limit) return false;
    this.active += 1;
    return true;
  }
  leave(): void {
    this.active = Math.max(0, this.active - 1);
  }
}

// Process-wide instances. Limits: 10 playground requests per visitor per minute, 120 in total;
// 4 streams at once; 5 demo sessions per visitor per minute, 300 in total.
export const playgroundLimiter = new WindowLimiter(10, 120, 60_000);
export const playgroundGate = new Gate(4);
export const sessionLimiter = new WindowLimiter(5, 300, 60_000);
/** Anonymous page views (documents, RSC payloads, prefetches, server actions): generous enough
 * that browsing never meets it (a page with its prefetches is about ten requests), tight enough
 * that one visitor cannot turn page views into unbounded admin API reads. The global ceiling is
 * far below the measured capacity of the stack (about 850 requests a second). */
export const pageLimiter = new WindowLimiter(180, 6000, 60_000);

/** True if this request may proceed in public demo mode. The playground has its own, tighter
 * limiter; static assets never reach the proxy. */
export function allowPageView(
  pathname: string,
  headers: Headers,
  limiter: WindowLimiter = pageLimiter,
  now = Date.now(),
): boolean {
  if (pathname === "/api/playground") return true;
  return limiter.take(clientAddress(headers), now);
}
