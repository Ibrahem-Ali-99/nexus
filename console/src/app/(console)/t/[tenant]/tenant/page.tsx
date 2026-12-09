import type { Metadata } from "next";
import { ActionForm } from "@/components/action-form";
import { Mono, Panel, PageHeader, Problem, State, Stat } from "@/components/ui";
import { requireSession, tryAdmin } from "@/lib/admin";
import { count, MISSING, when } from "@/lib/format";
import { purgeCache } from "@/lib/mutations";

export const metadata: Metadata = { title: "Tenant and projects" };

type TenantDetail = {
  id: string; name: string; status: string; status_changed_at: string | null; classification_floor: string;
  allowed_regions: string[]; allowed_models: string[] | null; usage_retention_days: number; rate_limit_mode: string;
  created_at: string; governance: Record<string, number>;
};
type Project = { id: string; name: string; status: string; created_at?: string };

export default async function TenantPage({ params }: { params: Promise<{ tenant: string }> }) {
  const { tenant } = await params;
  const session = await requireSession();
  const [detail, projects] = await Promise.all([
    tryAdmin<TenantDetail>(`/admin/v1/tenants/${tenant}`),
    tryAdmin<{ projects: Project[] }>(`/admin/v1/tenants/${tenant}/projects`),
  ]);
  if (!detail.ok) return (<><PageHeader title="Tenant" /><Problem error={detail.error} what="the tenant" /></>);
  const t = detail.data;
  return (
    <>
      <PageHeader title={t.name} description={<>Tenant <Mono>{t.id}</Mono>, created {when(t.created_at)}</>} />
      <div className="grid gap-4 xl:grid-cols-2">
        <Panel title="Policy" aside="tenant admins may only tighten these">
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm">
            <dt className="text-graphite">Status</dt>
            <dd>{t.status === "active" ? <State tone="pass">Active</State> : <State tone="hold">{t.status}</State>}</dd>
            <dt className="text-graphite">Privacy floor</dt>
            <dd>{t.classification_floor} <span className="text-2xs text-graphite">every request is at least this sensitive</span></dd>
            <dt className="text-graphite">Regions</dt>
            <dd>{t.allowed_regions.length ? t.allowed_regions.join(", ") : "any region"}</dd>
            <dt className="text-graphite">Model allow-list</dt>
            <dd>{t.allowed_models?.length ? t.allowed_models.map((m) => <Mono key={m}>{m} </Mono>) : "every registered model"}</dd>
            <dt className="text-graphite">Usage retention</dt>
            <dd>{t.usage_retention_days} days</dd>
            <dt className="text-graphite">Rate limiting</dt>
            <dd>{t.rate_limit_mode}</dd>
          </dl>
        </Panel>
        <Panel title="Governance summary">
          <dl className="grid grid-cols-3 gap-4">
            {Object.entries(t.governance).map(([k, v]) => <Stat key={k} label={k.replaceAll("_", " ")} value={count(v)} />)}
          </dl>
        </Panel>
      </div>
      <Panel title="Projects" className="mt-4">
        {!projects.ok ? <Problem error={projects.error} what="projects" /> : (
          <table className="w-full text-sm">
            <thead className="text-left text-xs text-graphite"><tr><th className="py-1 font-medium">Name</th><th className="py-1 font-medium">Id</th><th className="py-1 font-medium">State</th></tr></thead>
            <tbody>
              {projects.data.projects.map((p) => (
                <tr key={p.id} className="border-t border-rule">
                  <td className="py-1.5">{p.name}</td>
                  <td className="py-1.5"><Mono>{p.id}</Mono></td>
                  <td className="py-1.5">{p.status === "active" ? <State tone="pass">Active</State> : <State tone="neutral">{p.status ?? MISSING}</State>}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Panel>
      {session.role !== "viewer" ? (
        <Panel title="Response cache" className="mt-4">
          <p className="mb-3 text-sm text-graphite">Deletes every cached response of this tenant. Entries otherwise expire within a day. The purge is audited.</p>
          <ActionForm action={purgeCache} submit="Purge cache" tone="stop" confirm="Purge this tenant's response cache?">
            <input type="hidden" name="tenant" value={tenant} />
          </ActionForm>
        </Panel>
      ) : null}
    </>
  );
}
