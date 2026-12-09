import type { Metadata } from "next";
import { ActionForm } from "@/components/action-form";
import { Mono, Panel, PageHeader, Problem, State, Stat } from "@/components/ui";
import { requireSession, tryAdmin } from "@/lib/admin";
import { count, usd, when } from "@/lib/format";
import { setBudget, setLimits } from "@/lib/mutations";
import type { Budget } from "@/lib/types";

export const metadata: Metadata = { title: "Budgets and limits" };

type Project = { id: string; name: string; status: string };
type LimitRow = { api_key_id: string | null; requests_per_minute: number | null; tokens_per_minute: number | null; max_concurrency: number | null; updated_at: string };

export default async function Budgets({ params }: { params: Promise<{ tenant: string }> }) {
  const { tenant } = await params;
  const session = await requireSession();
  const base = `/admin/v1/tenants/${tenant}`;
  const [budget, projects, limits] = await Promise.all([
    tryAdmin<Budget>(`${base}/budget`),
    tryAdmin<{ projects: Project[] }>(`${base}/projects`),
    tryAdmin<{ limits: LimitRow[] }>(`${base}/limits`),
  ]);
  const projectBudgets = projects.ok
    ? await Promise.all(projects.data.projects.map(async (p) => ({ p, b: await tryAdmin<Budget>(`${base}/projects/${p.id}/budget`) })))
    : [];
  const tenantLimits = limits.ok ? limits.data.limits.find((l) => l.api_key_id === null) : undefined;
  const operator = session.role === "operator";
  return (
    <>
      <PageHeader
        title="Budgets and limits"
        description="Monthly (UTC) budgets: hard budgets refuse requests that would exceed them, soft budgets only alert. Each attempt reserves its worst case first, so concurrent requests cannot overspend a hard budget."
      />
      <div className="grid gap-4 xl:grid-cols-2">
        <Panel title="Tenant budget" aside={budget.ok ? `period from ${budget.data.period_start}` : undefined}>
          {budget.ok ? <BudgetView b={budget.data} /> : budget.error.status === 404 ? <p className="text-sm text-graphite">No tenant budget is set.</p> : <Problem error={budget.error} what="the budget" />}
          {operator ? (
            <ActionForm action={setBudget} submit="Save budget" className="mt-4 border-t border-rule pt-3">
              <input type="hidden" name="tenant" value={tenant} />
              <label className="flex flex-col gap-1 text-sm">
                <span className="text-2xs text-graphite">Monthly limit (USD)</span>
                <input name="limit_usd" inputMode="decimal" required defaultValue={budget.ok ? Number(budget.data.limit_usd).toFixed(2) : ""} className="w-32 rounded-md border border-rule bg-sheet px-2 py-1" />
              </label>
              <label className="flex flex-col gap-1 text-sm">
                <span className="text-2xs text-graphite">Mode</span>
                <select name="mode" defaultValue={budget.ok ? budget.data.mode : "hard"} className="rounded-md border border-rule bg-sheet px-2 py-1">
                  <option value="hard">Hard: refuse</option>
                  <option value="soft">Soft: alert only</option>
                </select>
              </label>
            </ActionForm>
          ) : (
            <p className="mt-3 text-2xs text-graphite">Only operators set the tenant budget.</p>
          )}
        </Panel>
        <Panel title="Tenant rate limits" aside={tenantLimits ? `updated ${when(tenantLimits.updated_at)}` : undefined}>
          <dl className="grid grid-cols-3 gap-4">
            <Stat label="Requests / minute" value={count(tenantLimits?.requests_per_minute)} />
            <Stat label="Tokens / minute" value={count(tenantLimits?.tokens_per_minute)} />
            <Stat label="Concurrent" value={count(tenantLimits?.max_concurrency)} />
          </dl>
          {operator ? (
            <ActionForm action={setLimits} submit="Save limits" className="mt-4 border-t border-rule pt-3">
              <input type="hidden" name="tenant" value={tenant} />
              {(["requests_per_minute", "tokens_per_minute", "max_concurrency"] as const).map((f) => (
                <label key={f} className="flex flex-col gap-1 text-sm">
                  <span className="text-2xs text-graphite">{({ requests_per_minute: "Requests / minute", tokens_per_minute: "Tokens / minute", max_concurrency: "Concurrent requests" } as const)[f]}</span>
                  <input name={f} inputMode="numeric" defaultValue={tenantLimits?.[f] ?? ""} placeholder="none" className="w-28 rounded-md border border-rule bg-sheet px-2 py-1" />
                </label>
              ))}
            </ActionForm>
          ) : null}
          <p className="mt-3 text-2xs text-graphite">An empty field removes that limit. Every gateway replica applies a change within its auth-cache interval (NEXUS_AUTH_CACHE_TTL_SECONDS, 10 seconds by default).</p>
        </Panel>
      </div>
      <Panel title="Project budgets" className="mt-4">
        {!projects.ok ? <Problem error={projects.error} what="projects" /> : (
          <table className="tabular w-full text-sm">
            <thead className="text-left text-xs text-graphite">
              <tr><th className="py-1 font-medium">Project</th><th className="py-1 font-medium">Mode</th><th className="py-1 text-right font-medium">Spent</th><th className="py-1 text-right font-medium">Reserved</th><th className="py-1 text-right font-medium">Limit</th><th className="py-1 pl-6 font-medium">State</th></tr>
            </thead>
            <tbody>
              {projectBudgets.map(({ p, b }) => (
                <tr key={p.id} className="border-t border-rule">
                  <td className="py-1.5">{p.name}</td>
                  {b.ok ? (
                    <>
                      <td className="py-1.5">{b.data.mode}</td>
                      <td className="py-1.5 text-right">{usd(b.data.spent_usd, 6)}</td>
                      <td className="py-1.5 text-right">{usd(b.data.reserved_usd, 6)}</td>
                      <td className="py-1.5 text-right">{usd(b.data.limit_usd, 6)}</td>
                      <td className="py-1.5 pl-6"><BudgetState b={b.data} /></td>
                    </>
                  ) : b.error.status === 404 ? (
                    <td colSpan={5} className="py-1.5 text-graphite">no budget</td>
                  ) : (
                    <td colSpan={5} className="py-1.5 text-stop">could not load ({b.error.status})</td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Panel>
      <Panel title="Per-key limits" className="mt-4">
        {!limits.ok ? <Problem error={limits.error} what="limits" /> : (
          <table className="tabular w-full text-sm">
            <thead className="text-left text-xs text-graphite">
              <tr><th className="py-1 font-medium">Key</th><th className="py-1 text-right font-medium">Requests / min</th><th className="py-1 text-right font-medium">Tokens / min</th><th className="py-1 text-right font-medium">Concurrent</th></tr>
            </thead>
            <tbody>
              {limits.data.limits.filter((l) => l.api_key_id).map((l) => (
                <tr key={l.api_key_id} className="border-t border-rule">
                  <td className="py-1.5"><Mono>{l.api_key_id}</Mono></td>
                  <td className="py-1.5 text-right">{count(l.requests_per_minute)}</td>
                  <td className="py-1.5 text-right">{count(l.tokens_per_minute)}</td>
                  <td className="py-1.5 text-right">{count(l.max_concurrency)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Panel>
    </>
  );
}

/** Share of the limit spent or reserved; a zero limit is fully used, never divided by a stand-in. */
function usedShare(b: Budget): number {
  const limit = Number(b.limit_usd);
  const used = Number(b.spent_usd) + Number(b.reserved_usd);
  return limit > 0 ? used / limit : 1;
}

function BudgetState({ b }: { b: Budget }) {
  const used = usedShare(b);
  if (used >= 1) return <State tone="stop">{b.mode === "hard" ? "Exhausted" : "Over limit"}</State>;
  if (used >= Number(b.soft_alert_ratio)) return <State tone="hold">Past alert ratio</State>;
  return <State tone="pass">Within budget</State>;
}

function BudgetView({ b }: { b: Budget }) {
  const actual = usedShare(b);
  const used = Math.min(actual, 1);
  return (
    <>
      <dl className="grid grid-cols-2 gap-4 sm:grid-cols-4">
        <Stat label="Spent" value={usd(b.spent_usd)} />
        <Stat label="Reserved (in flight)" value={usd(b.reserved_usd)} />
        <Stat label="Headroom" value={usd(b.headroom_usd)} />
        <Stat label="Limit" value={usd(b.limit_usd)} note={`${b.mode}, alert at ${Math.round(Number(b.soft_alert_ratio) * 100)}%`} />
      </dl>
      <div className="mt-3 h-2 rounded-full bg-paper" role="meter" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(used * 100)} aria-valuetext={`${(actual * 100).toFixed(2)}% of the limit used`} aria-label="Budget used">
        <div className={`h-2 rounded-full ${used >= 1 ? "bg-stop" : used >= Number(b.soft_alert_ratio) ? "bg-hold" : "bg-signal"}`} style={{ width: `${Math.max(used * 100, used > 0 ? 1 : 0)}%` }} />
      </div>
      <p className="mt-1 flex justify-between text-2xs text-graphite"><span>{(actual * 100).toFixed(2)}% used</span><BudgetState b={b} /></p>
    </>
  );
}
