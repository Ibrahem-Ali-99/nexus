import type { Metadata } from "next";
import Link from "next/link";
import { Mono, Panel, PageHeader, Problem, State } from "@/components/ui";
import { tryAdmin } from "@/lib/admin";
import { when } from "@/lib/format";
import { isSynthetic } from "@/lib/nav";
import { requireOperator } from "@/lib/operator";
import type { Tenant } from "@/lib/types";

export const metadata: Metadata = { title: "Tenants" };

export default async function Tenants() {
  await requireOperator();
  const list = await tryAdmin<{ tenants: Tenant[] }>("/admin/v1/tenants?limit=200");
  return (
    <>
      <PageHeader title="Tenants" description="Every tenant on this gateway. Tenant data is isolated by row-level security; this list is visible to operators only." />
      {!list.ok ? <Problem error={list.error} what="tenants" /> : (
        <Panel>
          <table className="w-full text-sm">
            <thead className="text-left text-xs text-graphite"><tr><th className="py-1 font-medium">Name</th><th className="py-1 font-medium">Id</th><th className="py-1 font-medium">Floor</th><th className="py-1 font-medium">Regions</th><th className="py-1 font-medium">Created</th><th className="py-1 font-medium">State</th></tr></thead>
            <tbody>
              {list.data.tenants.map((t) => (
                <tr key={t.id} className="border-t border-rule">
                  <td className="py-1.5"><Link href={`/t/${t.id}`} className="text-signal underline-offset-2 hover:underline">{t.name}</Link>{isSynthetic(t.name) ? <span className="ml-2"><State tone="synthetic">Demo workspace</State></span> : null}</td>
                  <td className="py-1.5"><Mono>{t.id}</Mono></td>
                  <td className="py-1.5">{t.classification_floor}</td>
                  <td className="py-1.5">{t.allowed_regions.length ? t.allowed_regions.join(", ") : "any"}</td>
                  <td className="py-1.5 text-xs">{when(t.created_at)}</td>
                  <td className="py-1.5">{t.status === "active" ? <State tone="pass">Active</State> : <State tone="hold">{t.status}</State>}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </Panel>
      )}
    </>
  );
}
