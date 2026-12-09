import "server-only";
import { redirect } from "next/navigation";
import { requireSession } from "./admin";

/** Platform pages are operator-only; the admin API enforces this too (PLATFORM_READ). */
export async function requireOperator() {
  const session = await requireSession();
  if (session.role !== "operator") redirect(session.tenantId ? `/t/${session.tenantId}` : "/");
  return session;
}
