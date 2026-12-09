import type { Metadata } from "next";
import { ActionForm } from "@/components/action-form";
import { Meter, Mono, Panel, PageHeader, Problem, State, Stat } from "@/components/ui";
import { requireSession, tryAdmin } from "@/lib/admin";
import { count, MISSING, usd, when } from "@/lib/format";
import { setShadowState } from "@/lib/mutations";

export const metadata: Metadata = { title: "Shadow policies" };

type Shadow = {
  name: string; target_route: string; definition: Record<string, unknown>; sample_rate: number;
  max_decisions: number; decisions_recorded: number; enabled: boolean; created_at: string; expires_at: string;
};
type Report = {
  decisions: number; agreed: number; no_eligible: number; live_ok: number;
  predicted_cost_delta_usd: string | number | null; agreement_rate: number | null;
  agreement_ci95: [number, number] | null; label: string;
};

export default async function Shadows({ params }: { params: Promise<{ tenant: string }> }) {
  const { tenant } = await params;
  const session = await requireSession();
  const list = await tryAdmin<{ shadow_policies: Shadow[] }>(`/admin/v1/tenants/${tenant}/shadow-policies`);
  const reports = list.ok
    ? await Promise.all(list.data.shadow_policies.map(async (s) => ({ s, r: await tryAdmin<Report>(`/admin/v1/tenants/${tenant}/shadow-policies/${s.name}/report`) })))
    : [];
  return (
    <>
      <PageHeader
        title="Shadow policies"
        description="A candidate policy decided beside a live route on a sample of requests. It never serves traffic and never calls a provider; it only records what it would have chosen."
      />
      {!list.ok ? <Problem error={list.error} what="shadow policies" /> : reports.length === 0 ? (
        <Panel><p className="text-sm text-graphite">No shadow policies. Create one with POST /admin/v1/tenants/&lt;id&gt;/shadow-policies.</p></Panel>
      ) : (
        <div className="space-y-4">
          {reports.map(({ s, r }) => (
            <Panel key={s.name} title={s.name} aside={<>beside <Mono>{s.target_route}</Mono></>}>
              <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_300px]">
                <div>
                  {r.ok ? (
                    <>
                      <dl className="grid grid-cols-2 gap-4 sm:grid-cols-4">
                        <Stat label="Decisions recorded" value={count(r.data.decisions)} note={`cap ${count(s.max_decisions)}`} />
                        <Stat
                          label="Agreement with live"
                          value={r.data.agreement_rate === null ? MISSING : `${(r.data.agreement_rate * 100).toFixed(1)}%`}
                          note={r.data.agreement_ci95 ? `95% CI ${(r.data.agreement_ci95[0] * 100).toFixed(1)}–${(r.data.agreement_ci95[1] * 100).toFixed(1)}%` : undefined}
                        />
                        <Stat label="No eligible model" value={count(r.data.no_eligible)} />
                        <Stat label="Predicted cost change" value={usd(r.data.predicted_cost_delta_usd, 6)} note="list prices, not realised" />
                      </dl>
                      <div className="mt-4 grid gap-4 sm:grid-cols-2">
                        <div>
                          <p className="mb-1.5 flex justify-between text-2xs text-graphite"><span>Agreement with the live route</span><span className="tabular">{r.data.agreement_rate === null ? MISSING : `${(r.data.agreement_rate * 100).toFixed(1)}%`}</span></p>
                          <Meter value={r.data.agreement_rate ?? 0} max={1} tone="signal" label="Agreement with the live route" />
                        </div>
                        <div>
                          <p className="mb-1.5 flex justify-between text-2xs text-graphite"><span>Recording cap used</span><span className="tabular">{count(s.decisions_recorded)} of {count(s.max_decisions)}</span></p>
                          <Meter value={s.decisions_recorded} max={s.max_decisions} tone={s.decisions_recorded >= s.max_decisions ? "hold" : "neutral"} label="Shadow recording cap used" />
                        </div>
                      </div>
                      <p className="mt-3 text-2xs text-graphite">{r.data.label}</p>
                    </>
                  ) : <Problem error={r.error} what="the report" />}
                  <pre className="mt-3 overflow-x-auto p-3 font-mono text-2xs">{JSON.stringify(s.definition, null, 2)}</pre>
                </div>
                <div className="space-y-2 text-sm">
                  <p>{s.enabled ? <State tone="pass">Recording</State> : <State tone="neutral">Paused</State>}</p>
                  <p className="text-graphite">Samples {(s.sample_rate * 100).toFixed(0)}% of requests. Expires {when(s.expires_at)}.</p>
                  {session.role !== "viewer" ? (
                    <ActionForm action={setShadowState} submit={s.enabled ? "Pause" : "Resume"} tone="plain">
                      <input type="hidden" name="tenant" value={tenant} />
                      <input type="hidden" name="name" value={s.name} />
                      <input type="hidden" name="enabled" value={s.enabled ? "false" : "true"} />
                    </ActionForm>
                  ) : null}
                </div>
              </div>
            </Panel>
          ))}
        </div>
      )}
    </>
  );
}
