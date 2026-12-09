import "server-only";
import { createCipheriv, createDecipheriv, hkdfSync, randomBytes } from "node:crypto";

/** What the console keeps about a signed-in user. The admin credential stays on the server:
 * it travels only inside an encrypted, HttpOnly cookie and is never sent to client code. */
export type Session = {
  token: string;
  role: "operator" | "tenant_admin" | "viewer";
  tenantId: string | null;
  kind: string;
  expiresAt: number; // epoch ms; the earlier of the credential's expiry and the session cap
};

export const SESSION_COOKIE = "nx_session";
export const SESSION_HOURS = 8;
const AAD = Buffer.from("nexus-console-session-v1");

function key(secret: string | undefined = process.env.CONSOLE_SESSION_SECRET): Buffer {
  if (!secret) throw new Error("CONSOLE_SESSION_SECRET is not set");
  const raw = Buffer.from(secret, "base64");
  if (raw.length < 32) throw new Error("CONSOLE_SESSION_SECRET must be >= 32 bytes, base64");
  // The public demo derives a different key: a cookie sealed by a console in any other mode
  // (an operator's, say, under a reused secret) cannot be opened by the public one, or back.
  const info = process.env.CONSOLE_PUBLIC_DEMO === "1" ? "session-cookie-public-demo" : "session-cookie";
  return Buffer.from(hkdfSync("sha256", raw, Buffer.alloc(0), info, 32));
}

export function seal(session: Session, secret?: string): string {
  const iv = randomBytes(12);
  const cipher = createCipheriv("aes-256-gcm", key(secret), iv);
  cipher.setAAD(AAD);
  const body = Buffer.concat([cipher.update(JSON.stringify(session), "utf8"), cipher.final()]);
  return Buffer.concat([iv, body, cipher.getAuthTag()]).toString("base64url");
}

/** The session, or null if the cookie is missing, tampered with, malformed or expired. */
export function open(value: string | undefined, secret?: string, now = Date.now()): Session | null {
  if (!value) return null;
  const raw = Buffer.from(value, "base64url");
  if (raw.length < 12 + 16 + 2) return null;
  try {
    const decipher = createDecipheriv("aes-256-gcm", key(secret), raw.subarray(0, 12));
    decipher.setAAD(AAD);
    decipher.setAuthTag(raw.subarray(raw.length - 16));
    const text = Buffer.concat([
      decipher.update(raw.subarray(12, raw.length - 16)),
      decipher.final(),
    ]).toString("utf8");
    const session = JSON.parse(text) as Session;
    if (typeof session.token !== "string" || typeof session.expiresAt !== "number") return null;
    return session.expiresAt > now ? session : null;
  } catch {
    return null; // authentication failed: treat as signed out
  }
}
