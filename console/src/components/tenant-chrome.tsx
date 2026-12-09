import { headers } from "next/headers";
import type { ReactNode } from "react";
import { tryAdmin } from "@/lib/admin";
import type { Session } from "@/lib/session";
import type { Tenant } from "@/lib/types";
import { TenantSelect } from "./tenant-select";

/** The tenant in the URL (/t/<id>/...), read from the request path set by the proxy. */
export async function activeTenant(): Promise<string | null> {
  const path = (await headers()).get("x-nexus-path") ?? "";
  const match = /^\/t\/([0-9a-f-]{36})(\/|$)/.exec(path);
  return match?.[1] ?? null;
}

export async function TenantChrome({
  session,
  slot,
  children,
}: {
  session: Session;
  slot: "nav" | "select";
  children?: (tenant: string | null) => ReactNode;
}) {
  const tenant = (await activeTenant()) ?? session.tenantId;
  if (slot === "nav") return <>{children?.(tenant)}</>;
  if (session.role !== "operator") {
    return <span className="text-sm text-graphite">Your tenant</span>;
  }
  const listing = await tryAdmin<{ tenants: Tenant[] }>("/admin/v1/tenants?limit=200", session);
  if (!listing.ok) return <span className="text-sm text-stop">Tenants unavailable</span>;
  return <TenantSelect tenants={listing.data.tenants} current={tenant} />;
}
