import type { Metadata } from "next";
import { Mono, Panel, PageHeader, Problem, State } from "@/components/ui";
import { tryAdmin } from "@/lib/admin";
import { compact, MISSING } from "@/lib/format";
import type { Model } from "@/lib/types";

export const metadata: Metadata = { title: "Models" };

export default async function Models({ params }: { params: Promise<{ tenant: string }> }) {
  const { tenant } = await params;
  const result = await tryAdmin<{ models: Model[] }>(`/admin/v1/tenants/${tenant}/models`);
  return (
    <>
      <PageHeader
        title="Models"
        description="Deployments this tenant can be routed to, with the facts the constraint filter checks. Endpoints and credential names stay on the server."
      />
      {!result.ok ? <Problem error={result.error} what="models" /> : (
        <Panel>
          <div className="overflow-x-auto">
            <table className="tabular w-full min-w-[900px] text-sm">
              <thead className="text-left text-xs text-graphite">
                <tr>
                  <th className="py-1 font-medium">Alias</th>
                  <th className="py-1 font-medium">Provider</th>
                  <th className="py-1 font-medium">Privacy tier</th>
                  <th className="py-1 font-medium">Region</th>
                  <th className="py-1 text-right font-medium">Context</th>
                  <th className="py-1 font-medium">Capabilities</th>
                  <th className="py-1 text-right font-medium">$ / Mtok in</th>
                  <th className="py-1 text-right font-medium">$ / Mtok out</th>
                  <th className="py-1 font-medium">State</th>
                </tr>
              </thead>
              <tbody>
                {result.data.models.map((m) => (
                  <tr key={m.alias} className="border-t border-rule align-top">
                    <td className="py-1.5"><Mono title={m.upstream_model}>{m.alias}</Mono></td>
                    <td className="py-1.5 text-xs">{m.provider.replaceAll("_", " ")}</td>
                    <td className="py-1.5">{m.privacy_tier}</td>
                    <td className="py-1.5">{m.region ?? MISSING}</td>
                    <td className="py-1.5 text-right">{compact(m.context_window)}</td>
                    <td className="py-1.5 text-xs">{m.capabilities.length ? m.capabilities.join(", ") : MISSING}</td>
                    <td className="py-1.5 text-right">{m.input_per_mtok ?? MISSING}</td>
                    <td className="py-1.5 text-right">{m.output_per_mtok ?? MISSING}</td>
                    <td className="py-1.5">
                      {!m.enabled ? <State tone="stop">Disabled</State> : !m.priced ? <State tone="hold">No price</State> : <State tone="pass">Available</State>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="mt-3 text-2xs text-graphite">A deployment without a price cannot be metered, so the filter excludes it.</p>
        </Panel>
      )}
    </>
  );
}
