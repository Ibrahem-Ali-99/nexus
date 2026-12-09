import type { Metadata } from "next";
import { Mono, Panel, PageHeader, Problem, State } from "@/components/ui";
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
        description={`Attempt outcomes in the latest ${decisions.length} decisions. Latency percentiles, breaker transitions and limiter state are on the Grafana dashboards shipped in deploy/compose.`}
      />
      <Panel title="Recovery" className="mb-4">
        <p className="text-sm">
          <State tone="hold">{count(recovered)} recovered by retry or fallback</State>{" "}
          <span className="mx-2 text-graphite">and</span>
          <State tone="stop">{count(failed)} failed after every attempt</State>
          <span className="ml-2 text-graphite">of {count(decisions.length)} decisions.</span>
        </p>
      </Panel>
      <Panel title="Attempts by deployment">
        <div className="overflow-x-auto">
          <table className="tabular w-full min-w-[640px] text-sm">
            <thead className="text-left text-xs text-graphite">
              <tr>
                <th className="py-1 font-medium">Deployment</th>
                {outcomes.map((o) => <th key={o} className="py-1 text-right font-medium">{o.replaceAll("_", " ")}</th>)}
                <th className="py-1 text-right font-medium">Success rate</th>
              </tr>
            </thead>
            <tbody>
              {[...perModel].sort().map(([model, m]) => {
                const total = [...m.values()].reduce((a, b) => a + b, 0);
                const ok = (m.get("ok") ?? 0) + (m.get("cache_hit") ?? 0);
                return (
                  <tr key={model} className="border-t border-rule">
                    <td className="py-1.5"><Mono>{model}</Mono></td>
                    {outcomes.map((o) => <td key={o} className="py-1.5 text-right">{count(m.get(o) ?? 0)}</td>)}
                    <td className="py-1.5 text-right">{ok === total ? percent(ok, total) : <State tone={ok === 0 ? "stop" : "hold"}>{percent(ok, total)}</State>}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </Panel>
    </>
  );
}
