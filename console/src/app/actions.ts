"use server";

import { cookies, headers } from "next/headers";
import { redirect } from "next/navigation";
import { admin, adminUrl } from "@/lib/admin";
import { clientAddress, DEMO_SESSION_KIND, DEMO_SESSION_MINUTES, demoConfig, publicDemo, sessionLimiter } from "@/lib/demo";
import { isSynthetic } from "@/lib/nav";
import { seal, SESSION_COOKIE, SESSION_HOURS, type Session } from "@/lib/session";
import type { Whoami } from "@/lib/types";

export type SignInState = { error: string | null };

/** Validates a pasted admin credential against the admin API, then keeps it server side in an
 * encrypted HttpOnly cookie. Server actions also verify the Origin header (CSRF). */
export async function signIn(_: SignInState, form: FormData): Promise<SignInState> {
  // Administration is never reachable from the public demo: it refuses pasted credentials.
  if (publicDemo()) return { error: "This is the public demo. Administration is not available here." };
  const token = String(form.get("token") ?? "").trim();
  if (!token || token.length > 512) return { error: "Paste an admin credential to sign in." };
  let who: Whoami;
  try {
    const response = await fetch(`${adminUrl()}/admin/v1/whoami`, {
      headers: { authorization: `Bearer ${token}` },
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(10_000),
    });
    if (response.status === 401 || response.status === 403) {
      return { error: "That credential was not accepted. Check it has not expired or been revoked." };
    }
    if (!response.ok) return { error: `The admin API answered ${response.status}.` };
    who = (await response.json()) as Whoami;
  } catch {
    return { error: "The admin API is not reachable. Start the gateway and try again." };
  }
  const cap = Date.now() + SESSION_HOURS * 3_600_000;
  const credentialEnd = who.expires_at ? Date.parse(who.expires_at) : Number.NaN;
  const expiresAt = Number.isFinite(credentialEnd) ? Math.min(cap, credentialEnd) : cap;
  (await cookies()).set(
    SESSION_COOKIE,
    seal({ token, role: who.role, tenantId: who.tenant_id, kind: who.kind, expiresAt }),
    {
      httpOnly: true,
      secure: process.env.NODE_ENV === "production",
      sameSite: "strict",
      path: "/",
      expires: new Date(expiresAt),
    },
  );
  redirect("/");
}

/** Public demo entry: a short, read-only session on the server-held viewer credential of the
 * synthetic tenant. Each visitor gets their own sealed cookie; nothing is shared between them
 * except read access to synthetic data. Refused unless the credential really is a viewer of a
 * synthetic demo tenant, so a misconfigured token can never open a privileged session. */
export async function startDemo(): Promise<SignInState> {
  if (!publicDemo()) return { error: "The public demo is not enabled on this console." };
  if (!sessionLimiter.take(clientAddress(await headers()))) {
    return { error: "Too many demo sessions from your network. Try again in a minute." };
  }
  let config;
  try {
    config = demoConfig();
  } catch {
    return { error: "The demo is not configured." };
  }
  const probe: Session = { token: config.viewerToken, role: "viewer", tenantId: null, kind: DEMO_SESSION_KIND, expiresAt: Date.now() + 60_000 };
  let who: Whoami;
  let tenant: { name: string };
  try {
    who = await admin<Whoami>("GET", "/admin/v1/whoami", undefined, probe);
    if (who.role !== "viewer" || !who.tenant_id) return { error: "The demo is not configured." };
    tenant = await admin<{ name: string }>("GET", `/admin/v1/tenants/${who.tenant_id}`, undefined, probe);
  } catch {
    return { error: "The demo is temporarily unavailable." };
  }
  if (!isSynthetic(tenant.name)) return { error: "The demo is not configured." };
  const cap = Date.now() + DEMO_SESSION_MINUTES * 60_000;
  const credentialEnd = who.expires_at ? Date.parse(who.expires_at) : Number.NaN;
  const expiresAt = Number.isFinite(credentialEnd) ? Math.min(cap, credentialEnd) : cap;
  (await cookies()).set(
    SESSION_COOKIE,
    seal({ token: config.viewerToken, role: "viewer", tenantId: who.tenant_id, kind: DEMO_SESSION_KIND, expiresAt }),
    { httpOnly: true, secure: process.env.NODE_ENV === "production", sameSite: "strict", path: "/", expires: new Date(expiresAt) },
  );
  redirect(`/t/${who.tenant_id}`);
}

export async function signOut(): Promise<void> {
  (await cookies()).delete(SESSION_COOKIE);
  redirect("/login");
}
