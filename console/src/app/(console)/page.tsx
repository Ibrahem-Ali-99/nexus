import { redirect } from "next/navigation";
import { Empty, PageHeader } from "@/components/ui";
import { requireSession, tryAdmin } from "@/lib/admin";
import { isSynthetic } from "@/lib/nav";
import type { Tenant } from "@/lib/types";

/** Sends tenant users to their tenant, and operators to the demo tenant (or the first one). */
export default async function Home() {
  const session = await requireSession();
  if (session.tenantId) redirect(`/t/${session.tenantId}`);
  const listing = await tryAdmin<{ tenants: Tenant[] }>("/admin/v1/tenants?limit=200", session);
  const tenants = listing.ok ? listing.data.tenants.filter((t) => t.status !== "deleted") : [];
  const pick = tenants.find((t) => isSynthetic(t.name)) ?? tenants[0];
  if (pick) redirect(`/t/${pick.id}`);
  return (
    <>
      <PageHeader title="No tenants yet" />
      <Empty>Create a tenant with the admin API, or run scripts/seed_demo.py for the demo tenant.</Empty>
    </>
  );
}
