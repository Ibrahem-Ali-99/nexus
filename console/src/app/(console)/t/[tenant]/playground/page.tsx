import type { Metadata } from "next";
import { Panel, PageHeader, Problem } from "@/components/ui";
import { requireSession, tryAdmin } from "@/lib/admin";
import { DEMO_SESSION_KIND, demoConfig, publicDemo } from "@/lib/demo";
import type { Model } from "@/lib/types";
import { Playground } from "./playground";

export const metadata: Metadata = { title: "Playground" };

export default async function PlaygroundPage({ params }: { params: Promise<{ tenant: string }> }) {
  const { tenant } = await params;
  const session = await requireSession();
  const configured = process.env.CONSOLE_PLAYGROUND_TENANT;
  const header = (
    <PageHeader
      title="Playground"
      description="Send a request through the gateway and watch it stream, with the routing decision it produced. Requests use a key held by the console server and are billed and audited like any other."
    />
  );
  if (!configured || configured !== tenant) {
    return (
      <>
        {header}
        <Panel>
          <p className="text-sm text-graphite">
            The playground serves one tenant, set by CONSOLE_PLAYGROUND_TENANT with a key of that tenant in
            CONSOLE_PLAYGROUND_KEY on the console server. {configured ? "Switch to that tenant to use it." : "It is not configured."}
          </p>
        </Panel>
      </>
    );
  }
  const demo = publicDemo() && session.kind === DEMO_SESSION_KIND;
  let approved: ReadonlySet<string> | null = null;
  if (demo) {
    try {
      approved = demoConfig().models;
    } catch {
      return (<>{header}<Panel><p className="text-sm text-graphite">The demo playground is not configured.</p></Panel></>);
    }
  }
  if (session.role === "viewer" && !demo) return (<>{header}<Panel><p className="text-sm text-graphite">Viewers cannot send requests.</p></Panel></>);
  const [models, routes] = await Promise.all([
    tryAdmin<{ models: Model[] }>(`/admin/v1/tenants/${tenant}/models`),
    tryAdmin<{ routes: { name: string; active_version: number | null }[] }>(`/admin/v1/tenants/${tenant}/routes`),
  ]);
  if (!models.ok) return (<>{header}<Problem error={models.error} what="models" /></>);
  const targets = [
    ...(routes.ok ? routes.data.routes.filter((r) => r.active_version).map((r) => ({ value: r.name, label: `${r.name} (route)` })) : []),
    ...models.data.models.map((m) => ({ value: m.alias, label: m.alias })),
  ].filter((t) => !approved || approved.has(t.value));
  return (<>{header}<Playground tenant={tenant} targets={targets} /></>);
}
