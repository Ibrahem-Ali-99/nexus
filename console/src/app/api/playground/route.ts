import { NextResponse, type NextRequest } from "next/server";
import { admin, AdminError, currentSession } from "@/lib/admin";
import { isSynthetic } from "@/lib/nav";
import type { Whoami } from "@/lib/types";

/** Streams a chat completion through the gateway with a server-held API key of the demo
 * tenant. The key never reaches the browser; only tenant admins and operators may use it,
 * only for the configured tenant, and only from this console's own origin. */
const MODEL = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$/;
const MAX_PROMPT = 4000;

function gatewayUrl(): string {
  const url = process.env.NEXUS_GATEWAY_URL ?? "http://127.0.0.1:8080";
  const host = new URL(url).hostname;
  if (!["127.0.0.1", "localhost", "[::1]", "::1"].includes(host)) throw new Error("NEXUS_GATEWAY_URL must be loopback");
  return url.replace(/\/$/, "");
}

export async function POST(request: NextRequest) {
  // Same check as server actions: the Origin's host must be the Host this request was sent to.
  const origin = request.headers.get("origin");
  let originHost: string | null = null;
  try {
    originHost = origin ? new URL(origin).host : null;
  } catch {
    originHost = null;
  }
  if (!originHost || originHost !== request.headers.get("host")) {
    return NextResponse.json({ error: "cross-origin request refused" }, { status: 403 });
  }
  const session = await currentSession();
  if (!session) return NextResponse.json({ error: "sign in first" }, { status: 401 });
  // The cookie alone is not proof: a revoked credential must stop working here too.
  let who: Whoami;
  try {
    who = await admin<Whoami>("GET", "/admin/v1/whoami", undefined, session);
  } catch (error) {
    if (error instanceof AdminError) return NextResponse.json({ error: "your credential is no longer valid" }, { status: 401 });
    throw error;
  }
  if (who.role === "viewer") return NextResponse.json({ error: "viewers cannot send requests" }, { status: 403 });
  const key = process.env.CONSOLE_PLAYGROUND_KEY;
  const tenant = process.env.CONSOLE_PLAYGROUND_TENANT;
  if (!key || !tenant) return NextResponse.json({ error: "the playground is not configured" }, { status: 503 });
  let body: { tenant?: unknown; model?: unknown; prompt?: unknown; classification?: unknown; max_tokens?: unknown };
  try {
    body = await request.json();
  } catch {
    return NextResponse.json({ error: "invalid JSON" }, { status: 400 });
  }
  if (body.tenant !== tenant || (who.tenant_id && who.tenant_id !== tenant)) {
    return NextResponse.json({ error: "the playground only serves its configured tenant" }, { status: 403 });
  }
  // Only a synthetic demo tenant may be driven from the console: a key of a real tenant,
  // configured by mistake, must not turn the console into a way to spend that tenant's budget.
  let detail: { name: string };
  try {
    detail = await admin<{ name: string }>("GET", `/admin/v1/tenants/${tenant}`, undefined, session);
  } catch (error) {
    if (error instanceof AdminError) return NextResponse.json({ error: "the playground tenant cannot be read" }, { status: 403 });
    throw error;
  }
  if (!isSynthetic(detail.name)) {
    return NextResponse.json({ error: "the playground serves synthetic demo tenants only" }, { status: 403 });
  }
  if (typeof body.model !== "string" || !MODEL.test(body.model)) return NextResponse.json({ error: "choose a model or route" }, { status: 422 });
  if (typeof body.prompt !== "string" || !body.prompt.trim() || body.prompt.length > MAX_PROMPT) {
    return NextResponse.json({ error: `write a prompt of at most ${MAX_PROMPT} characters` }, { status: 422 });
  }
  const tiers = ["public", "zdr", "restricted"];
  const classification = typeof body.classification === "string" && tiers.includes(body.classification) ? body.classification : null;
  const maxTokens = Number.isInteger(body.max_tokens) && (body.max_tokens as number) >= 1 && (body.max_tokens as number) <= 512 ? (body.max_tokens as number) : 128;
  let upstream: Response;
  try {
    upstream = await fetch(`${gatewayUrl()}/v1/chat/completions`, {
      method: "POST",
      headers: { authorization: `Bearer ${key}`, "content-type": "application/json" },
      body: JSON.stringify({
        model: body.model,
        messages: [{ role: "user", content: body.prompt }],
        max_tokens: maxTokens,
        stream: true,
        stream_options: { include_usage: true },
        ...(classification ? { nexus: { classification } } : {}),
      }),
      redirect: "error",
      signal: request.signal,
    });
  } catch {
    return NextResponse.json({ error: "the gateway is not reachable" }, { status: 502 });
  }
  const headers = new Headers({ "content-type": upstream.headers.get("content-type") ?? "application/json", "cache-control": "no-store" });
  for (const [name, value] of upstream.headers) {
    if (name.startsWith("x-nexus-")) headers.set(name, value); // request id, model, route reason
  }
  return new Response(upstream.body, { status: upstream.status, headers });
}
