import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { Funnel } from "@/components/funnel";
import { Mono, Panel, PageHeader, Problem, State } from "@/components/ui";
import { tryAdmin } from "@/lib/admin";
import { when } from "@/lib/format";
import type { Decision } from "@/lib/types";

export const metadata: Metadata = { title: "Decision" };

export default async function DecisionDetail({ params }: { params: Promise<{ tenant: string; id: string }> }) {
  const { tenant, id } = await params;
  if (!/^[0-9a-f-]{36}$/.test(id)) notFound();
  const result = await tryAdmin<Decision>(`/admin/v1/tenants/${tenant}/decisions/${id}`);
  if (!result.ok) {
    if (result.error.status === 404) notFound();
    return <Problem error={result.error} what="the decision" />;
  }
  const d = result.data;
  const shadow = Array.isArray(d.shadow) ? d.shadow : d.shadow ? [d.shadow] : [];
  return (
    <>
      <PageHeader
        title="Why this model"
        description={<>Request <Mono>{d.request_id}</Mono> at {when(d.ts)}</>}
        actions={<Link href={`/t/${tenant}/decisions`} className="text-sm text-signal underline-offset-2 hover:underline">All decisions</Link>}
      />
      <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_320px]">
        <Panel title="Constraint funnel" aside="checks in the order the gateway applies them">
          {d.candidates.length ? (
            <Funnel candidates={d.candidates} chosen={d.chosen} attempts={d.attempts} />
          ) : (
            <p className="text-sm text-graphite">No candidates were recorded for this decision.</p>
          )}
        </Panel>
        <Panel title="Decision">
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm">
            <dt className="text-graphite">Chosen</dt>
            <dd><Mono>{d.chosen ?? "none"}</Mono></dd>
            <dt className="text-graphite">Reason</dt>
            <dd><Mono>{d.reason_code}</Mono></dd>
            <dt className="text-graphite">Strategy</dt>
            <dd>{d.strategy}</dd>
            <dt className="text-graphite">Route</dt>
            <dd><Mono>{d.route ? `${d.route} v${d.route_version}` : "direct model request"}</Mono></dd>
            <dt className="text-graphite">Classification</dt>
            <dd>
              {d.classification_inputs.effective}
              <span className="block text-2xs text-graphite">
                tenant floor {d.classification_inputs.floor}
                {d.classification_inputs.requested ? `, requested ${d.classification_inputs.requested}` : ""}
              </span>
            </dd>
          </dl>
        </Panel>
      </div>
      <div className="mt-4 grid gap-4 xl:grid-cols-2">
        <Panel title="Attempts" aside="in order">
          {d.attempts.length === 0 ? (
            <p className="text-sm text-graphite">No upstream attempt was made.</p>
          ) : (
            <ol className="space-y-2">
              {d.attempts.map((a, i) => (
                <li key={i} className="flex items-center justify-between gap-3 rounded-md border border-rule px-3 py-2">
                  <span className="flex items-center gap-3">
                    <span className="tabular text-2xs text-graphite">{i + 1}</span>
                    <Mono>{a.model}</Mono>
                  </span>
                  <State tone={a.outcome === "ok" || a.outcome === "cache_hit" ? "pass" : a.outcome === "cancelled" ? "neutral" : "stop"}>
                    {a.outcome.replaceAll("_", " ")}
                    {a.status ? ` (${a.status})` : ""}
                  </State>
                </li>
              ))}
            </ol>
          )}
        </Panel>
        <Panel title="Shadow policies" aside="recorded, never served">
          {shadow.length === 0 ? (
            <p className="text-sm text-graphite">No shadow policy evaluated this request.</p>
          ) : (
            <pre className="overflow-x-auto font-mono text-2xs">{JSON.stringify(d.shadow, null, 2)}</pre>
          )}
        </Panel>
      </div>
    </>
  );
}
