"use client";

import { usePathname, useRouter } from "next/navigation";
import type { Tenant } from "@/lib/types";

/** Switches tenant while keeping the current page. Operators only; others see their tenant. */
export function TenantSelect({ tenants, current }: { tenants: Tenant[]; current: string | null }) {
  const router = useRouter();
  const path = usePathname();
  return (
    <label className="flex items-center gap-2 text-sm">
      <span className="text-graphite">Tenant</span>
      <select
        value={current ?? ""}
        onChange={(event) => {
          const next = event.target.value;
          const rest = current && path.startsWith(`/t/${current}`) ? path.slice(`/t/${current}`.length) : "";
          router.push(`/t/${next}${rest.split("/").slice(0, 2).join("/")}`);
        }}
        className="max-w-56 rounded-md border border-rule bg-sheet px-2 py-1"
      >
        {current ? null : <option value="">Choose a tenant</option>}
        {tenants.map((t) => (
          <option key={t.id} value={t.id}>
            {t.name}
            {t.status !== "active" ? ` (${t.status})` : ""}
          </option>
        ))}
      </select>
    </label>
  );
}
