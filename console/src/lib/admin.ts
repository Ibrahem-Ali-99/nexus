import "server-only";
import { cookies } from "next/headers";
import { redirect } from "next/navigation";
import { DEMO_SESSION_KIND, publicDemo } from "./demo";
import { isAllowed, type Method } from "./paths";
import { open, SESSION_COOKIE, type Session } from "./session";

export class AdminError extends Error {
  constructor(
    readonly status: number,
    readonly detail: string,
  ) {
    super(`${status}: ${detail}`);
  }
}

export function adminUrl(): string {
  const url = process.env.NEXUS_ADMIN_URL ?? "http://127.0.0.1:8081";
  const host = new URL(url).hostname;
  // The admin API is loopback-only (ADR-023); refuse to send credentials anywhere else.
  if (!["127.0.0.1", "localhost", "[::1]", "::1"].includes(host)) {
    throw new Error("NEXUS_ADMIN_URL must be a loopback address");
  }
  return url.replace(/\/$/, "");
}

export async function currentSession(): Promise<Session | null> {
  const session = open((await cookies()).get(SESSION_COOKIE)?.value);
  // The public demo serves demo viewer sessions only, whatever else could be decrypted.
  if (session && publicDemo() && (session.kind !== DEMO_SESSION_KIND || session.role !== "viewer")) return null;
  return session;
}

/** The signed-in session, or a redirect to sign-in. */
export async function requireSession(): Promise<Session> {
  const session = await currentSession();
  if (!session) redirect("/login");
  return session;
}

/** Calls the admin API as the signed-in user. Only allow-listed paths are reachable. */
export async function admin<T>(
  method: Method,
  path: string,
  body?: unknown,
  session?: Session,
): Promise<T> {
  if (!isAllowed(method, path)) throw new AdminError(400, "path not allowed by the console");
  // The public demo is read-only by construction: no write leaves this process, whatever the
  // session or credential (the admin API also refuses viewer writes, independently).
  if (publicDemo() && method !== "GET") throw new AdminError(403, "the public demo is read-only");
  const active = session ?? (await requireSession());
  let response: Response;
  try {
    response = await fetch(adminUrl() + path, {
      method,
      headers: {
        authorization: `Bearer ${active.token}`,
        ...(body === undefined ? {} : { "content-type": "application/json" }),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(10_000),
    });
  } catch {
    throw new AdminError(503, "The admin API is not reachable. Check that the gateway is running.");
  }
  if (response.status === 401) redirect("/login?expired=1");
  if (!response.ok) {
    let detail = response.statusText;
    try {
      const parsed = (await response.json()) as { detail?: unknown };
      if (typeof parsed.detail === "string") detail = parsed.detail;
      else if (parsed.detail !== undefined) detail = "The request was not valid.";
    } catch {
      /* keep the status text */
    }
    throw new AdminError(response.status, detail);
  }
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

/** Like admin(), but returns the error instead of throwing, for pages that render it. */
export async function tryAdmin<T>(
  path: string,
  session?: Session,
): Promise<{ ok: true; data: T } | { ok: false; error: AdminError }> {
  try {
    return { ok: true, data: await admin<T>("GET", path, undefined, session) };
  } catch (error) {
    if (error instanceof AdminError) return { ok: false, error };
    throw error; // redirects and programming errors propagate
  }
}
