import "server-only";
import { tryAdmin } from "./admin";

export type AuditRecord = {
  seq: number;
  at: string;
  actor_kind: string;
  actor_id: string | null;
  actor_role: string | null;
  tenant_id: string | null;
  action: string;
  target_type: string | null;
  target_id: string | null;
  outcome: string;
  details: Record<string, unknown>;
  prev_hash: string;
  hash: string;
};

/** A tenant's audit records, oldest first, reading up to `pages` pages of 200. */
export async function tenantAudit(tenant: string, pages = 5) {
  const records: AuditRecord[] = [];
  let after = 0;
  for (let i = 0; i < pages; i += 1) {
    const page = await tryAdmin<{ records: AuditRecord[] }>(
      `/admin/v1/tenants/${tenant}/audit?after=${after}&limit=200`,
    );
    if (!page.ok) return { ok: false as const, error: page.error };
    records.push(...page.data.records);
    if (page.data.records.length < 200) return { ok: true as const, records, complete: true };
    after = page.data.records.at(-1)!.seq;
  }
  return { ok: true as const, records, complete: false };
}
