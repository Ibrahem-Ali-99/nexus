import type { Metadata } from "next";
import { Mono, Panel, PageHeader, Problem, State } from "@/components/ui";
import { requireSession, tryAdmin } from "@/lib/admin";
import { tenantAudit } from "@/lib/audit";
import { count, when } from "@/lib/format";

export const metadata: Metadata = { title: "Audit trail" };

type Verify = { ok: boolean; checked: number; first_seq?: number; first_broken_seq?: number | null; anchor?: string };

export default async function Audit({ params, searchParams }: { params: Promise<{ tenant: string }>; searchParams: Promise<{ action?: string }> }) {
  const { tenant } = await params;
  const { action } = await searchParams;
  const session = await requireSession();
  const [audit, verify] = await Promise.all([
    tenantAudit(tenant),
    session.role === "operator" ? tryAdmin<Verify>("/admin/v1/audit/verify") : null,
  ]);
  return (
    <>
      <PageHeader
        title="Audit trail"
        description="Every administrative change and denial, in one hash chain: each record's hash covers its content and the previous record's hash, so an edited or deleted record breaks the chain."
      />
      <Panel title="Chain integrity" className="mb-4">
        {verify === null ? (
          <p className="text-sm text-graphite">Verifying the whole chain is an operator action; the chain spans every tenant.</p>
        ) : verify.ok ? (
          verify.data.ok ? (
            <p className="text-sm"><State tone="pass">Intact</State> <span className="text-graphite">{count(verify.data.checked)} records re-hashed from #{verify.data.first_seq} just now.</span></p>
          ) : (
            <p className="text-sm"><State tone="stop">Broken</State> <span className="text-graphite">first broken record #{verify.data.first_broken_seq ?? "?"}{verify.data.anchor ? `, anchor ${verify.data.anchor}` : ""}.</span></p>
          )
        ) : <Problem error={verify.error} what="the verification" />}
      </Panel>
      <Panel title="Records for this tenant" aside={audit.ok && !audit.complete ? "first 1000 shown" : undefined}>
        {!audit.ok ? <Problem error={audit.error} what="the audit trail" /> : (
          <>
            <form method="get" className="mb-3 flex items-end gap-2 text-sm">
              <label className="flex flex-col gap-1">
                <span className="text-2xs text-graphite">Action</span>
                <select name="action" defaultValue={action ?? ""} className="rounded-md border border-rule bg-sheet px-2 py-1">
                  <option value="">Every action</option>
                  {[...new Set(audit.records.map((r) => r.action))].sort().map((a) => <option key={a}>{a}</option>)}
                </select>
              </label>
              <button className="rounded-md border border-rule bg-sheet px-3 py-1 hover:bg-signal-wash">Filter</button>
            </form>
            <div className="overflow-x-auto">
              <table className="tabular w-full min-w-[900px] text-sm">
                <thead className="text-left text-xs text-graphite">
                  <tr><th className="py-1 font-medium">#</th><th className="py-1 font-medium">When</th><th className="py-1 font-medium">Action</th><th className="py-1 font-medium">Actor</th><th className="py-1 font-medium">Target</th><th className="py-1 font-medium">Outcome</th><th className="py-1 font-medium">Hash</th></tr>
                </thead>
                <tbody>
                  {[...audit.records].reverse().filter((r) => !action || r.action === action).map((r) => (
                    <tr key={r.seq} className="border-t border-rule align-top">
                      <td className="py-1.5">{r.seq}</td>
                      <td className="py-1.5 text-xs whitespace-nowrap">{when(r.at)}</td>
                      <td className="py-1.5"><Mono>{r.action}</Mono></td>
                      <td className="py-1.5 text-xs">{r.actor_role ?? r.actor_kind}</td>
                      <td className="py-1.5"><Mono>{r.target_type ? `${r.target_type}:${(r.target_id ?? "").slice(0, 24)}` : "—"}</Mono></td>
                      <td className="py-1.5">{r.outcome === "ok" || r.outcome === "success" ? <State tone="pass">{r.outcome}</State> : <State tone="stop">{r.outcome}</State>}</td>
                      <td className="py-1.5"><Mono title={`prev ${r.prev_hash}`}>{r.hash.slice(0, 12)}</Mono></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        )}
      </Panel>
    </>
  );
}
