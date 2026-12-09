import { describe, expect, it } from "vitest";
import { open, seal, type Session } from "@/lib/session";

const SECRET = Buffer.alloc(32, 7).toString("base64");
const session: Session = { token: "nx_admin_secret", role: "viewer", tenantId: "t", kind: "credential", expiresAt: Date.now() + 60_000 };

describe("session cookie", () => {
  it("round-trips and never contains the credential in clear", () => {
    const sealed = seal(session, SECRET);
    expect(sealed).not.toContain("nx_admin_secret");
    expect(open(sealed, SECRET)).toEqual(session);
  });
  it("rejects tampering, another key, expiry and junk", () => {
    const sealed = seal(session, SECRET);
    const flipped = Buffer.from(sealed, "base64url");
    flipped[20] = (flipped[20] ?? 0) ^ 1;
    expect(open(flipped.toString("base64url"), SECRET)).toBeNull();
    expect(open(sealed, Buffer.alloc(32, 8).toString("base64"))).toBeNull();
    expect(open(seal({ ...session, expiresAt: Date.now() - 1 }, SECRET), SECRET)).toBeNull();
    expect(open("not-a-cookie", SECRET)).toBeNull();
    expect(open(undefined, SECRET)).toBeNull();
  });
  it("refuses a short secret", () => {
    expect(() => seal(session, Buffer.alloc(8).toString("base64"))).toThrow(/32 bytes/);
  });
});
