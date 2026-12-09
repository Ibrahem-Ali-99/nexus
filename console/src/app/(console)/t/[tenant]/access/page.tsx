import type { Metadata } from "next";
import { ActionForm } from "@/components/action-form";
import { Mono, Panel, PageHeader, Problem, State } from "@/components/ui";
import { requireSession, tryAdmin } from "@/lib/admin";
import { when } from "@/lib/format";
import { revokeCredential, revokeKey } from "@/lib/mutations";

export const metadata: Metadata = { title: "Access" };

type Key = { id: string; project_id: string | null; prefix: string; classification_floor: string; allowed_models: string[]; expires_at: string | null; revoked_at: string | null; created_at: string };
type Credential = { id: string; role: string; name: string; prefix: string; created_at: string; expires_at: string; revoked_at: string | null };

function keyState(revoked: string | null, expires: string | null) {
  if (revoked) return <State tone="neutral">Revoked</State>;
  if (expires && Date.parse(expires) < Date.now()) return <State tone="neutral">Expired</State>;
  return <State tone="pass">Active</State>;
}

export default async function Access({ params }: { params: Promise<{ tenant: string }> }) {
  const { tenant } = await params;
  const session = await requireSession();
  const [keys, credentials] = await Promise.all([
    tryAdmin<{ keys: Key[] }>(`/admin/v1/tenants/${tenant}/keys`),
    tryAdmin<{ credentials: Credential[] }>(`/admin/v1/credentials?tenant_id=${tenant}`),
  ]);
  const canWrite = session.role !== "viewer";
  return (
    <>
      <PageHeader
        title="Access"
        description="API keys call the gateway; admin credentials call this console and the admin API. Only prefixes are stored and shown: a secret is displayed once, when it is issued."
      />
      <Panel title="API keys">
        {!keys.ok ? <Problem error={keys.error} what="keys" /> : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[760px] text-sm">
              <thead className="text-left text-xs text-graphite"><tr><th className="py-1 font-medium">Prefix</th><th className="py-1 font-medium">Project</th><th className="py-1 font-medium">Floor</th><th className="py-1 font-medium">Created</th><th className="py-1 font-medium">State</th><th className="py-1"><span className="sr-only">Actions</span></th></tr></thead>
              <tbody>
                {keys.data.keys.map((k) => (
                  <tr key={k.id} className="border-t border-rule">
                    <td className="py-1.5"><Mono title={k.id}>{k.prefix}…</Mono></td>
                    <td className="py-1.5"><Mono>{k.project_id?.slice(0, 8) ?? "—"}</Mono></td>
                    <td className="py-1.5">{k.classification_floor}</td>
                    <td className="py-1.5 text-xs">{when(k.created_at)}</td>
                    <td className="py-1.5">{keyState(k.revoked_at, k.expires_at)}</td>
                    <td className="py-1.5 text-right">
                      {canWrite && !k.revoked_at ? (
                        <ActionForm action={revokeKey} submit="Revoke" tone="stop" confirm={`Revoke key ${k.prefix}? Clients using it stop working.`}>
                          <input type="hidden" name="tenant" value={tenant} />
                          <input type="hidden" name="key" value={k.id} />
                        </ActionForm>
                      ) : null}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>
      <Panel title="Admin credentials" className="mt-4">
        {!credentials.ok ? <Problem error={credentials.error} what="credentials" /> : (
          <table className="w-full text-sm">
            <thead className="text-left text-xs text-graphite"><tr><th className="py-1 font-medium">Name</th><th className="py-1 font-medium">Role</th><th className="py-1 font-medium">Prefix</th><th className="py-1 font-medium">Expires</th><th className="py-1 font-medium">State</th><th className="py-1"><span className="sr-only">Actions</span></th></tr></thead>
            <tbody>
              {credentials.data.credentials.map((c) => (
                <tr key={c.id} className="border-t border-rule">
                  <td className="py-1.5">{c.name}</td>
                  <td className="py-1.5">{c.role.replace("_", " ")}</td>
                  <td className="py-1.5"><Mono>{c.prefix}…</Mono></td>
                  <td className="py-1.5 text-xs">{when(c.expires_at)}</td>
                  <td className="py-1.5">{keyState(c.revoked_at, c.expires_at)}</td>
                  <td className="py-1.5 text-right">
                    {canWrite && !c.revoked_at ? (
                      <ActionForm action={revokeCredential} submit="Revoke" tone="stop" confirm={`Revoke ${c.name}? Anyone signed in with it is signed out.`}>
                        <input type="hidden" name="tenant" value={tenant} />
                        <input type="hidden" name="credential" value={c.id} />
                      </ActionForm>
                    ) : null}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Panel>
    </>
  );
}
