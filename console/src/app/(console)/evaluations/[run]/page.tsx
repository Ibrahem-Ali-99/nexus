import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { Mono, Panel, PageHeader, Problem, State } from "@/components/ui";
import { tryAdmin } from "@/lib/admin";
import { MISSING, usd, when } from "@/lib/format";
import { requireOperator } from "@/lib/operator";

export const metadata: Metadata = { title: "Experiment run" };

type Interval = [number, number];
// The admin API registers any report that carries the gate's fields, so everything beyond
// those is optional here and shown as missing rather than assumed.
type ArmSummary = { kind?: string; items?: number; quality_mean?: number; quality_ci?: Interval; error_rate?: number; error_rate_ci?: Interval; cost_total_usd?: number; latency_ms?: { p50: number | null; p95: number | null }; models_chosen?: Record<string, number> };
type Comparison = { against?: string; quality_delta?: number; quality_delta_ci?: Interval; cost_ratio?: number | null; verdicts?: Record<string, string>; verdict?: string };
type Report = { experiment?: string; dataset?: string; baseline?: string; items?: number; arms?: Record<string, ArmSummary>; comparisons?: Record<string, Comparison>; regression?: boolean; label?: string; thresholds?: Record<string, number | null>; route_fingerprints?: Record<string, string> };
type RunDetail = { run_id: string; git_sha: string; dataset_fingerprint: string; registered_at: string; report: Report };

const num = (n: unknown, f: (n: number) => string) => (typeof n === "number" && Number.isFinite(n) ? f(n) : MISSING);
const ci = (c?: Interval, f = (n: number) => n.toFixed(3)) => (c ? `${f(c[0])} to ${f(c[1])}` : MISSING);

function verdictTone(v: string) {
  return v === "pass" ? "pass" : v === "regression" ? "stop" : "hold";
}

export default async function RunPage({ params }: { params: Promise<{ run: string }> }) {
  await requireOperator();
  const { run } = await params;
  if (!/^[a-z0-9][a-z0-9._-]{0,199}$/.test(run)) notFound();
  const result = await tryAdmin<RunDetail>(`/admin/v1/evaluations/runs/${run}`);
  if (!result.ok) {
    if (result.error.status === 404) notFound();
    return <Problem error={result.error} what="the run" />;
  }
  const { report } = result.data;
  return (
    <>
      <PageHeader
        title={report.experiment ?? result.data.run_id}
        description={<>Run <Mono>{result.data.run_id}</Mono>, commit <Mono>{result.data.git_sha.slice(0, 12)}</Mono>, registered {when(result.data.registered_at)}</>}
        actions={<Link href="/evaluations" className="text-sm text-signal underline-offset-2 hover:underline">All runs</Link>}
      />
      <p className="mb-4 text-sm text-graphite">{report.label ? `${report.label}. ` : ""}Dataset <Mono>{report.dataset ?? MISSING}</Mono>, {num(report.items, String)} items, baseline arm <Mono>{report.baseline ?? MISSING}</Mono>.</p>
      <Panel title="Comparisons against the baseline" className="mb-4">
        <table className="tabular w-full text-sm">
          <thead className="text-left text-xs text-graphite"><tr><th className="py-1 font-medium">Arm</th><th className="py-1 font-medium">Quality change (95% CI)</th><th className="py-1 font-medium">Cost ratio</th><th className="py-1 font-medium">Checks</th><th className="py-1 font-medium">Verdict</th></tr></thead>
          <tbody>
            {Object.entries(report.comparisons ?? {}).map(([arm, c]) => (
              <tr key={arm} className="border-t border-rule align-top">
                <td className="py-1.5"><Mono>{arm}</Mono></td>
                <td className="py-1.5">{num(c.quality_delta, (d) => `${d >= 0 ? "+" : ""}${d.toFixed(3)}`)} <span className="text-2xs text-graphite">({ci(c.quality_delta_ci)})</span></td>
                <td className="py-1.5">{num(c.cost_ratio, (r) => `${r.toFixed(2)}×`)}</td>
                <td className="py-1.5 text-xs">{Object.entries(c.verdicts ?? {}).map(([k, v]) => <span key={k} className="mr-3"><State tone={verdictTone(v)}>{k.replaceAll("_", " ")}: {v}</State></span>)}</td>
                <td className="py-1.5">{c.verdict ? <State tone={verdictTone(c.verdict)}>{c.verdict}</State> : MISSING}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Panel>
      <Panel title="Arms">
        <div className="overflow-x-auto">
          <table className="tabular w-full min-w-[860px] text-sm">
            <thead className="text-left text-xs text-graphite"><tr><th className="py-1 font-medium">Arm</th><th className="py-1 font-medium">Kind</th><th className="py-1 text-right font-medium">Quality</th><th className="py-1 text-right font-medium">Error rate</th><th className="py-1 text-right font-medium">Cost</th><th className="py-1 text-right font-medium">p95 latency</th><th className="py-1 font-medium">Models chosen</th></tr></thead>
            <tbody>
              {Object.entries(report.arms ?? {}).map(([arm, a]) => (
                <tr key={arm} className="border-t border-rule align-top">
                  <td className="py-1.5"><Mono>{arm}</Mono>{arm === report.baseline ? <span className="ml-1 text-2xs text-graphite">baseline</span> : null}</td>
                  <td className="py-1.5">{a.kind ?? MISSING}</td>
                  <td className="py-1.5 text-right">{num(a.quality_mean, (q) => q.toFixed(3))}</td>
                  <td className="py-1.5 text-right">{num(a.error_rate, (e) => `${(e * 100).toFixed(1)}%`)}</td>
                  <td className="py-1.5 text-right">{usd(a.cost_total_usd, 6)}</td>
                  <td className="py-1.5 text-right">{a.latency_ms?.p95 == null ? MISSING : `${a.latency_ms.p95.toFixed(0)} ms`}</td>
                  <td className="py-1.5 text-xs">{a.models_chosen ? Object.entries(a.models_chosen).map(([m, n]) => <div key={m}><Mono>{m}</Mono> × {n}</div>) : MISSING}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {report.route_fingerprints ? (
          <dl className="mt-3 grid grid-cols-[auto_1fr] gap-x-3 text-2xs">
            {Object.entries(report.route_fingerprints).map(([arm, f]) => (
              <div key={arm} className="contents"><dt className="text-graphite">{arm} fingerprint</dt><dd className="truncate font-mono">{f}</dd></div>
            ))}
          </dl>
        ) : null}
      </Panel>
    </>
  );
}
