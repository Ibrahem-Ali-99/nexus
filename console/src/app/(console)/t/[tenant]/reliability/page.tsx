import type { Metadata } from "next";
import { Kpi, Mono, Panel, PageHeader, Problem, State } from "@/components/ui";
import { tryAdmin } from "@/lib/admin";
import { count, percent } from "@/lib/format";
import type { Decision } from "@/lib/types";

export const metadata: Metadata = { title: "Reliability" };

/** Attempt outcomes per deployment, from the most recent decision records. Latency and
 * breaker history live in Prometheus/Grafana (deploy/compose, OB-2), not in this API. */
export default async function Reliability({ params }: { params: Promise<{ tenant: string }> }) {
  const { tenant } = await params;
  const result = await tryAdmin<{ decisions: Decision[] }>(`/admin/v1/tenants/${tenant}/decisions?limit=200`);
  if (!result.ok) return (<><PageHeader title="Reliability" /><Problem error={result.error} what="decisions" /></>);
  const decisions = result.data.decisions;
  const perModel = new Map<string, Map<string, number>>();
  let recovered = 0;
  let failed = 0;
  for (const d of decisions) {
    for (const a of d.attempts) {
      const m = perModel.get(a.model) ?? new Map<string, number>();
      m.set(a.outcome, (m.get(a.outcome) ?? 0) + 1);
      perModel.set(a.model, m);
    }
    const last = d.attempts.at(-1)?.outcome;
    if (d.attempts.length > 1 && last === "ok") recovered += 1;
    if (last && last !== "ok" && last !== "cache_hit") failed += 1;
  }
  const outcomes = [...new Set([...perModel.values()].flatMap((m) => [...m.keys()]))].sort();
  return (
    <>
      <PageHeader
        title="Reliability"
        description={`Attempt outcomes in the latest ${decisions.length} decisions; upstream success counts only attempts sent to the provider. Latency percentiles, breaker transitions and limiter state are on the Grafana dashboards shipped in deploy/compose.`}
      />
      <dl className="mb-4 grid gap-3 sm:grid-cols-3">
        <Kpi label="Decisions examined" value={count(decisions.length)} note="the latest decisions for this tenant" />
        <Kpi label="Recovered by retry or fallback" value={count(recovered)} note={`${percent(recovered, decisions.length)} of decisions needed a second attempt and succeeded`} />
        <Kpi label="Failed after every attempt" value={count(failed)} note={`${percent(failed, decisions.length)} of decisions; the client received an error`} />
      </dl>
      <Panel title="Attempts by deployment">
        <div className="overflow-x-auto">
          <table className="tabular w-full min-w-[640px] text-sm">
            <thead className="text-left text-xs text-graphite">
              <tr>
                <th className="py-1 font-medium">Deployment</th>
                {outcomes.map((o) => <th key={o} className="py-1 text-right font-medium">{label(o)}</th>)}
                <th className="py-1 text-right font-medium" title="ok ÷ attempts sent to the provider">Upstream success</th>
                <th className="w-[26%] py-1 pl-4 font-medium">Outcome mix</th>
              </tr>
            </thead>
            <tbody>
              {[...perModel].sort().map(([model, m]) => {
                // Only attempts that reached the provider say anything about its reliability:
                // budget refusals, open circuits and cache hits never called it.
                const reached = [...m].filter(([o]) => !NOT_SENT.has(o)).reduce((a, [, n]) => a + n, 0);
                const ok = m.get("ok") ?? 0;
                return (
                  <tr key={model} className="border-t border-rule">
                    <td className="py-1.5"><Mono>{model}</Mono></td>
                    {outcomes.map((o) => <td key={o} className="py-1.5 text-right">{count(m.get(o) ?? 0)}</td>)}
                    <td className="py-1.5 text-right">{reached === 0 ? "—" : ok === reached ? percent(ok, reached) : <State tone={ok === 0 ? "stop" : "hold"}>{percent(ok, reached)}</State>}</td>
                    <td className="py-1.5 pl-4"><Mix counts={m} /></td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        <ul className="mt-3 flex flex-wrap gap-x-4 gap-y-1 text-2xs text-graphite">
          {outcomes.map((o) => (
            <li key={o} className="flex items-center gap-1.5">
              <span aria-hidden="true" className="h-2 w-2 rounded-[2px]" style={{ background: colour(o) }} />
              {label(o)}
            </li>
          ))}
        </ul>
      </Panel>
    </>
  );
}

/** Outcome colours: green is success only, red failures that reached the provider, amber what
 * protection stopped (circuit, budget); the cache is neutral blue. */
function colour(outcome: string): string {
  return outcome === "ok" ? "var(--pass)" : outcome === "cache_hit" ? "var(--s1)" : outcome === "circuit_open" ? "var(--hold)" : outcome === "budget_exceeded" ? "var(--s7)" : "var(--stop)";
}

/** One deployment's attempts as a segmented bar (decorative: the counts are in the row). */
function Mix({ counts }: { counts: Map<string, number> }) {
  const total = [...counts.values()].reduce((a, n) => a + n, 0);
  if (!total) return null;
  return (
    <span aria-hidden="true" className="flex h-2 w-full gap-0.5 overflow-hidden rounded-full">
      {[...counts].sort().filter(([, n]) => n > 0).map(([o, n]) => (
        <span key={o} className="h-full first:rounded-l-full last:rounded-r-full" style={{ width: `${(n / total) * 100}%`, background: colour(o) }} />
      ))}
    </span>
  );
}

/** Outcomes decided before any provider call. */
const NOT_SENT = new Set(["budget_exceeded", "circuit_open", "cache_hit"]);

function label(outcome: string): string {
  const text = outcome.replaceAll("_", " ");
  return outcome === "ok" ? "OK" : text.charAt(0).toUpperCase() + text.slice(1);
}
