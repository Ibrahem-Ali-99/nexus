import type { Metadata } from "next";
import Link from "next/link";
import { Empty, Mono, Panel, PageHeader, Problem, State } from "@/components/ui";
import { tryAdmin } from "@/lib/admin";
import { when } from "@/lib/format";

export const metadata: Metadata = { title: "Routing policies" };

type RouteRow = { name: string; versions: number; latest: number; active_version: number | null; updated_at: string };

export default async function Routes({ params }: { params: Promise<{ tenant: string }> }) {
  const { tenant } = await params;
  const result = await tryAdmin<{ routes: RouteRow[] }>(`/admin/v1/tenants/${tenant}/routes`);
  return (
    <>
      <PageHeader
        title="Routing policies"
        description="Named routes clients call as a model. Versions are immutable; one version is live. Activating a version needs a passing evaluation bound to that exact definition."
      />
      {!result.ok ? (
        <Problem error={result.error} what="routes" />
      ) : (
        <Panel>
          {result.data.routes.length === 0 ? (
            <Empty>No routes yet. Create one with POST /admin/v1/tenants/&lt;id&gt;/routes.</Empty>
          ) : (
            <table className="tabular w-full text-sm">
              <thead className="text-left text-xs text-graphite">
                <tr>
                  <th className="py-1 font-medium">Route</th>
                  <th className="py-1 font-medium">Live version</th>
                  <th className="py-1 font-medium">Versions</th>
                  <th className="py-1 font-medium">Last change</th>
                </tr>
              </thead>
              <tbody>
                {result.data.routes.map((r) => (
                  <tr key={r.name} className="border-t border-rule">
                    <td className="py-2">
                      <Link className="text-signal underline-offset-2 hover:underline" href={`/t/${tenant}/routes/${r.name}`}>
                        <Mono>{r.name}</Mono>
                      </Link>
                    </td>
                    <td className="py-2">
                      {r.active_version ? <State tone="pass">v{r.active_version}</State> : <State tone="neutral">none</State>}
                      {r.active_version && r.latest > r.active_version ? (
                        <span className="ml-2 text-2xs text-graphite">v{r.latest} not live</span>
                      ) : null}
                    </td>
                    <td className="py-2">{r.versions}</td>
                    <td className="py-2 text-xs">{when(r.updated_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </Panel>
      )}
    </>
  );
}
