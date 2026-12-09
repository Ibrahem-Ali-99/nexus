import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { ActionForm } from "@/components/action-form";
import { Mono, Panel, PageHeader, Problem, State } from "@/components/ui";
import { requireSession, tryAdmin } from "@/lib/admin";
import { tenantAudit } from "@/lib/audit";
import { when } from "@/lib/format";
import { activateRoute, deactivateRoute } from "@/lib/mutations";

export const metadata: Metadata = { title: "Route" };

type Version = { version: number; definition: Record<string, unknown>; created_at: string; active: boolean };
type Run = { run_id: string; experiment: string; regression: boolean; registered_at: string; git_sha: string };

export default async function RouteDetail({ params }: { params: Promise<{ tenant: string; name: string[] }> }) {
  const { tenant, name: parts } = await params;
  const name = parts.map(decodeURIComponent).join("/");
  if (!/^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$/.test(name)) notFound();
  const session = await requireSession();
  const [route, audit, runs] = await Promise.all([
    tryAdmin<{ name: string; versions: Version[] }>(`/admin/v1/tenants/${tenant}/routes/${name}`),
    tenantAudit(tenant),
    session.role === "operator" ? tryAdmin<{ runs: Run[] }>("/admin/v1/evaluations/runs?limit=50") : null,
  ]);
  if (!route.ok) {
    if (route.error.status === 404) notFound();
    return <Problem error={route.error} what="the route" />;
  }
  const versions = [...route.data.versions].reverse();
  const live = versions.find((v) => v.active);
  const activations = audit.ok
    ? audit.records.filter((r) => (r.action === "route.activate" || r.action === "route.create") && r.target_id === name && "evaluation_gate" in r.details)
    : [];
  const canWrite = session.role !== "viewer";
  return (
    <>
      <PageHeader
        title={name}
        description={live ? <>Live: version {live.version}. Clients call it as <Mono>model: &quot;{name}&quot;</Mono>.</> : "No version is live."}
        actions={<Link href={`/t/${tenant}/routes`} className="text-sm text-graphite hover:text-ink">All routes</Link>}
      />
      <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_380px]">
        <ol aria-label="Route history, newest first" className="relative space-y-4 before:absolute before:top-4 before:bottom-4 before:left-[9px] before:w-0.5 before:bg-rule">
          {versions.map((v) => {
            const evidence = activations.filter((a) => Number(a.details.version) === v.version);
            const models = modelsOf(v.definition);
            return (
              <li key={v.version} className="relative pl-8">
                <span
                  aria-hidden="true"
                  className={`absolute top-4 left-0 h-5 w-5 rounded-full border-[3px] ring-4 ring-paper ${v.active ? "border-signal bg-signal-wash" : "border-rule-strong bg-sheet"}`}
                />
                <Panel
                  title={<span className="flex items-center gap-2">Version {v.version} {v.active ? <State tone="pass">Live</State> : <State tone="neutral">Not live</State>}</span>}
                  aside={`Created ${when(v.created_at)}`}
                >
                  <dl className="mb-3 flex flex-wrap items-center gap-x-6 gap-y-2 text-sm">
                    <div><dt className="text-2xs text-graphite">Strategy</dt><dd className="font-medium">{String(v.definition.strategy ?? "—")}</dd></div>
                    {models.length ? (
                      <div className="min-w-0">
                        <dt className="text-2xs text-graphite">Models considered</dt>
                        <dd className="mt-0.5 flex flex-wrap gap-1.5">
                          {models.map((m) => <span key={m} className="rounded-md bg-raised px-1.5 py-0.5 font-mono text-2xs ring-1 ring-rule">{m}</span>)}
                        </dd>
                      </div>
                    ) : null}
                  </dl>
                  <details>
                    <summary className="cursor-pointer text-2xs text-graphite hover:text-ink">Definition</summary>
                    <pre className="mt-2 overflow-x-auto p-3 font-mono text-2xs">{JSON.stringify(v.definition, null, 2)}</pre>
                  </details>
                  {evidence.length ? <Evidence records={evidence} /> : null}
                </Panel>
              </li>
            );
          })}
        </ol>
        <div className="space-y-4">
          <Panel title="Activate a version">
            <p className="mb-3 text-sm text-graphite">
              The gateway checks the run: registered, clean, at most 30 days old, a passing verdict, an
              arm with this exact definition, and a baseline equal to the live version.
            </p>
            {canWrite ? (
              <ActionForm action={activateRoute} submit="Activate">
                <input type="hidden" name="tenant" value={tenant} />
                <input type="hidden" name="name" value={name} />
                <label className="flex flex-col gap-1 text-sm">
                  <span className="text-2xs text-graphite">Version</span>
                  <select name="version" className="rounded-md border border-rule bg-sheet px-2 py-1">
                    {versions.map((v) => <option key={v.version} value={v.version}>v{v.version}{v.active ? " (live)" : ""}</option>)}
                  </select>
                </label>
                <label className="flex min-w-0 flex-1 flex-col gap-1 text-sm">
                  <span className="text-2xs text-graphite">Evaluation run</span>
                  {runs && runs.ok ? (
                    <select name="run" className="rounded-md border border-rule bg-sheet px-2 py-1">
                      {runs.data.runs.map((r) => (
                        <option key={r.run_id} value={r.run_id}>
                          {r.run_id} {r.regression ? "(regression)" : ""}
                        </option>
                      ))}
                    </select>
                  ) : (
                    <input name="run" placeholder="eval-…" className="rounded-md border border-rule bg-sheet px-2 py-1 font-mono text-2xs" />
                  )}
                </label>
              </ActionForm>
            ) : (
              <p className="text-sm text-graphite">Viewers cannot activate routes.</p>
            )}
          </Panel>
          {canWrite && live ? (
            <Panel title="Take the route offline">
              <ActionForm action={deactivateRoute} submit="Deactivate" tone="stop" confirm={`Deactivate ${name}? Requests to it will fail until a version is activated.`}>
                <input type="hidden" name="tenant" value={tenant} />
                <input type="hidden" name="name" value={name} />
              </ActionForm>
            </Panel>
          ) : null}
        </div>
      </div>
    </>
  );
}

/** Model aliases named anywhere in a route definition (models, candidates, rules), in order. */
function modelsOf(definition: unknown): string[] {
  const out: string[] = [];
  const walk = (v: unknown, key?: string) => {
    if (typeof v === "string" && key && /^(model|models|candidates|fallback|fallbacks|default)$/.test(key) && !out.includes(v)) out.push(v);
    else if (Array.isArray(v)) v.forEach((x) => walk(x, key));
    else if (v && typeof v === "object") Object.entries(v).forEach(([k, x]) => walk(x, k));
  };
  walk(definition);
  return out;
}

function Evidence({ records }: { records: { seq: number; at: string; details: Record<string, unknown> }[] }) {
  return (
    <div className="mt-3 border-t border-rule pt-3">
      <h3 className="mb-2 text-xs font-semibold">Activation evidence (audit)</h3>
      {records.map((r) => (
        <dl key={r.seq} className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs">
          <dt className="text-graphite">Gate</dt>
          <dd>{r.details.evaluation_gate === "pass" ? <State tone="pass">passed</State> : <State tone="hold">{String(r.details.evaluation_gate)}</State>}</dd>
          {["evaluation_run", "evaluated_arm", "evaluation_baseline", "route_fingerprint", "dataset_fingerprint"].map((k) =>
            r.details[k] ? (
              <div key={k} className="contents">
                <dt className="text-graphite">{k.replaceAll("_", " ")}</dt>
                <dd className="truncate font-mono text-2xs" title={String(r.details[k])}>{String(r.details[k])}</dd>
              </div>
            ) : null,
          )}
          <dt className="text-graphite">When</dt>
          <dd>{when(r.at)} (audit #{r.seq})</dd>
        </dl>
      ))}
    </div>
  );
}
