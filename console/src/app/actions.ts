"use server";

import { cookies } from "next/headers";
import { redirect } from "next/navigation";
import { adminUrl } from "@/lib/admin";
import { seal, SESSION_COOKIE, SESSION_HOURS } from "@/lib/session";
import type { Whoami } from "@/lib/types";

export type SignInState = { error: string | null };

/** Validates a pasted admin credential against the admin API, then keeps it server side in an
 * encrypted HttpOnly cookie. Server actions also verify the Origin header (CSRF). */
export async function signIn(_: SignInState, form: FormData): Promise<SignInState> {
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

export async function signOut(): Promise<void> {
  (await cookies()).delete(SESSION_COOKIE);
  redirect("/login");
}

export async function setTheme(form: FormData): Promise<void> {
  const value = String(form.get("theme"));
  const jar = await cookies();
  if (value === "light" || value === "dark") {
    jar.set("nx_theme", value, { sameSite: "strict", path: "/", maxAge: 31_536_000 });
  } else {
    jar.delete("nx_theme");
  }
}
