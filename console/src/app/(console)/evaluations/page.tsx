import type { Metadata } from "next";
import Link from "next/link";
import { Mono, Panel, PageHeader, Problem, State } from "@/components/ui";
import { tryAdmin } from "@/lib/admin";
import { when } from "@/lib/format";
import { requireOperator } from "@/lib/operator";

export const metadata: Metadata = { title: "Experiments" };

type Run = { run_id: string; experiment: string; dataset: string; dataset_fingerprint: string; git_sha: string; regression: boolean; registered_at: string };

export default async function Evaluations() {
  await requireOperator();
  const runs = await tryAdmin<{ runs: Run[] }>("/admin/v1/evaluations/runs?limit=200");
  return (
    <>
      <PageHeader
        title="Experiments"
        description="Registered offline evaluation runs (M7). Each is tied to a clean git commit, a dataset fingerprint and a seed. A run is the evidence a route activation must cite."
      />
      {!runs.ok ? <Problem error={runs.error} what="evaluation runs" /> : (
        <Panel>
          <div className="overflow-x-auto">
            <table className="w-full min-w-[860px] text-sm">
              <thead className="text-left text-xs text-graphite"><tr><th className="py-1 font-medium">Run</th><th className="py-1 font-medium">Experiment</th><th className="py-1 font-medium">Dataset</th><th className="py-1 font-medium">Commit</th><th className="py-1 font-medium">Verdict</th><th className="py-1 font-medium">Registered</th></tr></thead>
              <tbody>
                {runs.data.runs.map((r) => (
                  <tr key={r.run_id} className="border-t border-rule">
                    <td className="py-1.5"><Link href={`/evaluations/${r.run_id}`} className="text-signal underline-offset-2 hover:underline"><Mono>{r.run_id}</Mono></Link></td>
                    <td className="py-1.5">{r.experiment}</td>
                    <td className="py-1.5"><Mono>{r.dataset}</Mono></td>
                    <td className="py-1.5"><Mono>{r.git_sha.slice(0, 8)}</Mono></td>
                    <td className="py-1.5">{r.regression ? <State tone="stop">Regression</State> : <State tone="pass">No regression</State>}</td>
                    <td className="py-1.5 text-xs">{when(r.registered_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Panel>
      )}
    </>
  );
}
