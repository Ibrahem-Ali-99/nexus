import type { Metadata } from "next";
import Link from "next/link";
import { Empty, Mono, Panel, PageHeader, Problem, State } from "@/components/ui";
import { tryAdmin } from "@/lib/admin";
import { shortId, when } from "@/lib/format";
import type { Decision } from "@/lib/types";

export const metadata: Metadata = { title: "Decisions" };

const PAGE = 50;

export default async function Decisions({
  params,
  searchParams,
}: {
  params: Promise<{ tenant: string }>;
  searchParams: Promise<{ before?: string; before_id?: string; reason?: string; model?: string }>;
}) {
  const { tenant } = await params;
  const q = await searchParams;
  const cursor =
    q.before && q.before_id && /^[0-9a-f-]{36}$/.test(q.before_id) && !Number.isNaN(Date.parse(q.before))
      ? `&before=${encodeURIComponent(q.before)}&before_id=${q.before_id}`
      : "";
  const result = await tryAdmin<{ decisions: Decision[] }>(
    `/admin/v1/tenants/${tenant}/decisions?limit=${PAGE}${cursor}`,
  );
  if (!result.ok) return (<><PageHeader title="Decisions" /><Problem error={result.error} what="decisions" /></>);
  const all = result.data.decisions;
  const shown = all.filter(
    (d) => (!q.reason || d.reason_code === q.reason) && (!q.model || d.chosen === q.model),
  );
  const last = all.at(-1);
  // The active filter stays selectable even when this page holds none of its values.
  const reasons = [...new Set([...all.map((d) => d.reason_code), ...(q.reason ? [q.reason] : [])])].sort();
  const models = [...new Set([...(all.map((d) => d.chosen).filter(Boolean) as string[]), ...(q.model ? [q.model] : [])])].sort();
  const filters = `${q.reason ? `&reason=${encodeURIComponent(q.reason)}` : ""}${q.model ? `&model=${encodeURIComponent(q.model)}` : ""}`;
  return (
    <>
      <PageHeader
        title="Decisions"
        description="Every request's routing decision: what was considered, what was excluded and why, and each attempt. Prompts and responses are not stored."
      />
      <form className="mb-3 flex flex-wrap items-end gap-3 text-sm" method="get">
        <label className="flex flex-col gap-1">
          <span className="text-2xs text-graphite">Reason</span>
          <select name="reason" defaultValue={q.reason ?? ""} className="rounded-md border border-rule bg-sheet px-2 py-1">
            <option value="">Any reason</option>
            {reasons.map((r) => <option key={r}>{r}</option>)}
          </select>
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-2xs text-graphite">Chosen model</span>
          <select name="model" defaultValue={q.model ?? ""} className="rounded-md border border-rule bg-sheet px-2 py-1">
            <option value="">Any model</option>
            {models.map((m) => <option key={m}>{m}</option>)}
          </select>
        </label>
        {q.before ? <input type="hidden" name="before" value={q.before} /> : null}
        {q.before_id ? <input type="hidden" name="before_id" value={q.before_id} /> : null}
        <button className="rounded-md border border-rule bg-sheet px-3 py-1 hover:bg-signal-wash">Filter</button>
        <p className="text-2xs text-graphite">Filters apply to this page of {all.length} decisions.</p>
      </form>
      <Panel>
        {shown.length === 0 ? (
          <Empty>
            {all.length === 0
              ? "No decisions yet. Send a request through the gateway."
              : "None of the decisions on this page match. Try older decisions or clear the filters."}
          </Empty>
        ) : (
          <div className="overflow-x-auto">
            <table className="tabular w-full min-w-[760px] text-sm">
              <thead className="text-left text-xs text-graphite">
                <tr>
                  <th className="py-1 font-medium">Time</th>
                  <th className="py-1 font-medium">Request</th>
                  <th className="py-1 font-medium">Route</th>
                  <th className="py-1 font-medium">Chosen</th>
                  <th className="py-1 font-medium">Reason</th>
                  <th className="py-1 font-medium">Excluded</th>
                  <th className="py-1 font-medium">Attempts</th>
                </tr>
              </thead>
              <tbody>
                {shown.map((d) => {
                  const excluded = d.candidates.filter((c) => c.status !== "eligible").length;
                  const final = d.attempts.at(-1)?.outcome;
                  return (
                    <tr key={d.request_id} className="border-t border-rule hover:bg-signal-wash/40">
                      <td className="py-1.5 pr-3 whitespace-nowrap text-xs">{when(d.ts)}</td>
                      <td className="py-1.5 pr-3">
                        <Link className="text-signal underline-offset-2 hover:underline" href={`/t/${tenant}/decisions/${d.request_id}`}>
                          <Mono title={d.request_id}>{shortId(d.request_id)}</Mono>
                        </Link>
                      </td>
                      <td className="py-1.5 pr-3"><Mono>{d.route ? `${d.route} v${d.route_version}` : "—"}</Mono></td>
                      <td className="py-1.5 pr-3"><Mono>{d.chosen ?? "—"}</Mono></td>
                      <td className="py-1.5 pr-3"><Mono>{d.reason_code}</Mono></td>
                      <td className="py-1.5 pr-3">{excluded ? <State tone="hold">{excluded}</State> : "0"}</td>
                      <td className="py-1.5">
                        {d.attempts.length === 0 ? "—" : (
                          <State tone={final === "ok" || final === "cache_hit" ? (d.attempts.length > 1 ? "hold" : "pass") : "stop"}>
                            {d.attempts.length > 1 ? `${d.attempts.length} attempts, ${final}` : final}
                          </State>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </Panel>
      {last && all.length === PAGE ? (
        <Link
          className="mt-3 inline-block text-sm font-medium text-signal underline-offset-2 hover:underline"
          href={`/t/${tenant}/decisions?before=${encodeURIComponent(last.ts)}&before_id=${last.request_id}${filters}`}
        >
          Older decisions
        </Link>
      ) : null}
    </>
  );
}
