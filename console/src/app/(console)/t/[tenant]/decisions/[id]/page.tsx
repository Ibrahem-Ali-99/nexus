import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { Funnel } from "@/components/funnel";
import { Icon } from "@/components/icons";
import { Mono, Panel, PageHeader, Problem, State } from "@/components/ui";
import { tryAdmin } from "@/lib/admin";
import { usd, when } from "@/lib/format";
import type { Decision } from "@/lib/types";

export const metadata: Metadata = { title: "Decision" };

type ShadowEntry = Record<string, unknown>;

export default async function DecisionDetail({ params }: { params: Promise<{ tenant: string; id: string }> }) {
  const { tenant, id } = await params;
  if (!/^[0-9a-f-]{36}$/.test(id)) notFound();
  const result = await tryAdmin<Decision>(`/admin/v1/tenants/${tenant}/decisions/${id}`);
  if (!result.ok) {
    if (result.error.status === 404) notFound();
    return <Problem error={result.error} what="the decision" />;
  }
  const d = result.data;
  const shadow: ShadowEntry[] = Array.isArray(d.shadow) ? d.shadow : d.shadow ? [d.shadow] : [];
  const excluded = d.candidates.filter((c) => c.status !== "eligible").length;
  const final = d.attempts.at(-1);
  const served = final && (final.outcome === "ok" || final.outcome === "cache_hit");
  return (
    <>
      <PageHeader
        title="Why this model"
        description={
          <>
            Request <Mono>{d.request_id}</Mono>, {when(d.ts)}
          </>
        }
        actions={
          <Link href={`/t/${tenant}/decisions`} className="flex items-center gap-1 text-sm text-graphite hover:text-ink">
            <Icon name="arrowLeft" size={14} /> All decisions
          </Link>
        }
      />
      <section aria-label="Verdict" className="mb-4 grid gap-px overflow-hidden rounded-lg border border-rule bg-rule shadow-panel sm:grid-cols-2 xl:grid-cols-4">
        {[
          ["Served by", d.chosen ? <Mono key="c">{d.chosen}</Mono> : "no model", served ? <State key="s" tone="pass">served</State> : final ? <State key="s" tone="stop">{final.outcome.replaceAll("_", " ")}</State> : <State key="s" tone="neutral">no attempt</State>],
          ["Because", <Mono key="r">{d.reason_code}</Mono>, <span key="t" className="text-2xs text-graphite">strategy {d.strategy}</span>],
          ["Candidates", `${d.candidates.length - excluded} of ${d.candidates.length} eligible`, excluded ? <State key="e" tone="hold">{excluded} excluded by policy</State> : <State key="e" tone="pass">none excluded</State>],
          ["Route", d.route ? <Mono key="ro">{`${d.route} v${d.route_version}`}</Mono> : "direct model request", <span key="cl" className="text-2xs text-graphite">classification {d.classification_inputs.effective} (tenant floor {d.classification_inputs.floor})</span>],
        ].map(([label, value, note], i) => (
          <div key={i} className="bg-sheet px-4 py-3.5">
            <p className="text-2xs text-graphite">{label}</p>
            <p className="mt-1 text-[15px] font-semibold">{value}</p>
            <div className="mt-1.5">{note}</div>
          </div>
        ))}
      </section>
      <Panel title="Constraint funnel" description="Every candidate through the policy checks, in the order the gateway applies them. Policy constraints never relax.">
        {d.candidates.length ? (
          <Funnel candidates={d.candidates} chosen={d.chosen} attempts={d.attempts} />
        ) : (
          <p className="text-sm text-graphite">No candidates were recorded for this decision.</p>
        )}
      </Panel>
      <div className="mt-4 grid gap-4 xl:grid-cols-2">
        <Panel title="Attempts" description="Upstream calls in order; a failed attempt falls back to the next eligible model.">
          {d.attempts.length === 0 ? (
            <p className="text-sm text-graphite">No upstream attempt was made.</p>
          ) : (
            <ol className="relative space-y-3 before:absolute before:top-3 before:bottom-3 before:left-[11px] before:w-px before:bg-rule">
              {d.attempts.map((a, i) => {
                const ok = a.outcome === "ok" || a.outcome === "cache_hit";
                return (
                  <li key={i} className="relative flex items-center justify-between gap-3 pl-9">
                    <span
                      className={`tabular absolute left-0 flex h-6 w-6 items-center justify-center rounded-full text-2xs font-semibold ring-4 ring-sheet ${ok ? "bg-pass-wash text-pass" : "bg-stop-wash text-stop"}`}
                    >
                      {i + 1}
                    </span>
                    <Mono>{a.model}</Mono>
                    <State tone={ok ? "pass" : a.outcome === "cancelled" ? "neutral" : "stop"}>
                      {a.outcome.replaceAll("_", " ")}
                      {a.status ? ` (${a.status})` : ""}
                    </State>
                  </li>
                );
              })}
            </ol>
          )}
        </Panel>
        <Panel title="Shadow policies" description="What candidate policies would have chosen. Recorded, never served.">
          {shadow.length === 0 ? (
            <p className="text-sm text-graphite">No shadow policy evaluated this request.</p>
          ) : (
            <ul className="space-y-3">
              {shadow.map((s, i) => (
                <ShadowCard key={i} entry={s} served={d.chosen} />
              ))}
            </ul>
          )}
        </Panel>
      </div>
    </>
  );
}

function ShadowCard({ entry, served }: { entry: ShadowEntry; served: string | null }) {
  const name = String(entry.name ?? entry.policy ?? "shadow policy");
  const chosen = entry.chosen ? String(entry.chosen) : null;
  const agreement = typeof entry.agreement === "boolean" ? entry.agreement : chosen === served;
  const delta = entry.predicted_cost_delta_usd;
  const known = new Set(["name", "policy", "chosen", "agreement", "predicted_cost_delta_usd", "excluded", "strategy", "reason_code", "policy_version"]);
  const rest = Object.entries(entry).filter(([k]) => !known.has(k));
  return (
    <li className="rounded-md border border-rule bg-raised p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <Mono>{name}</Mono>
        {agreement ? <State tone="pass">agrees</State> : <State tone="signal">would differ</State>}
      </div>
      <div className="mt-3 grid grid-cols-[1fr_auto_1fr] items-center gap-2 text-sm">
        <div className="min-w-0">
          <p className="text-2xs text-graphite">Served</p>
          <p className="truncate font-mono text-2xs">{served ?? "none"}</p>
        </div>
        <Icon name="arrowRight" className="text-faint" />
        <div className="min-w-0">
          <p className="text-2xs text-graphite">Shadow choice</p>
          <p className="truncate font-mono text-2xs">{chosen ?? "none"}</p>
        </div>
      </div>
      <dl className="mt-3 flex flex-wrap gap-x-5 gap-y-1 text-2xs text-graphite">
        {entry.strategy ? <div><dt className="inline">Strategy </dt><dd className="inline text-ink">{String(entry.strategy)}</dd></div> : null}
        {entry.reason_code ? <div><dt className="inline">Reason </dt><dd className="inline font-mono text-ink">{String(entry.reason_code)}</dd></div> : null}
        {typeof delta === "number" ? (
          <div>
            <dt className="inline">Predicted cost change </dt>
            <dd className="tabular inline text-ink">{delta > 0 ? "+" : ""}{usd(delta, 7)}</dd>
          </div>
        ) : null}
        {entry.policy_version ? <div><dt className="inline">Version </dt><dd className="inline font-mono text-ink">{String(entry.policy_version)}</dd></div> : null}
      </dl>
      {rest.length ? <pre className="mt-2 overflow-x-auto p-2 font-mono text-2xs">{JSON.stringify(Object.fromEntries(rest), null, 2)}</pre> : null}
    </li>
  );
}
