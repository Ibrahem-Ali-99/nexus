import type { Metadata } from "next";
import { Mono, Panel, PageHeader, Problem, State } from "@/components/ui";
import { adminUrl, tryAdmin } from "@/lib/admin";
import { requireOperator } from "@/lib/operator";

export const metadata: Metadata = { title: "Platform health" };

async function readiness(): Promise<{ ok: boolean; status: number | null }> {
  try {
    const r = await fetch(`${adminUrl()}/readyz`, { cache: "no-store", signal: AbortSignal.timeout(5000) });
    return { ok: r.ok, status: r.status };
  } catch {
    return { ok: false, status: null };
  }
}

export default async function Platform() {
  await requireOperator();
  const [ready, config] = await Promise.all([readiness(), tryAdmin<{ settings: Record<string, unknown>; fingerprint: string }>("/admin/v1/config")]);
  return (
    <>
      <PageHeader title="Platform health" description="Readiness of this gateway replica and its effective configuration. Secrets show only whether they are configured." />
      <Panel title="Readiness" className="mb-4">
        <p className="text-sm">
          {ready.ok ? <State tone="pass">Ready</State> : <State tone="stop">Not ready</State>}{" "}
          <span className="text-graphite">/readyz answered {ready.status ?? "nothing"}. It checks the database and the shared limiter, and turns false while draining.</span>
        </p>
      </Panel>
      <Panel title="Effective configuration" aside={config.ok ? <>fingerprint <Mono>{config.data.fingerprint.slice(0, 16)}</Mono></> : undefined}>
        {!config.ok ? <Problem error={config.error} what="the configuration" /> : (
          <dl className="grid gap-x-6 gap-y-1 text-sm md:grid-cols-2">
            {Object.entries(config.data.settings).map(([k, v]) => (
              <div key={k} className="flex justify-between gap-3 border-t border-rule py-1">
                <dt><Mono>{k}</Mono></dt>
                <dd className="truncate text-right">{v === null ? <span className="text-graphite">not set</span> : v === "configured" ? <State tone="pass">configured</State> : <Mono>{String(v)}</Mono>}</dd>
              </div>
            ))}
          </dl>
        )}
        <p className="mt-3 text-2xs text-graphite">Replicas with the same fingerprint run the same non-secret configuration.</p>
      </Panel>
    </>
  );
}
