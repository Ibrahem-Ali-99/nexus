/** Formatting that never invents a value: missing data renders as an em dash, not zero. */
export const MISSING = "—";

export function usd(value: string | number | null | undefined, digits = 4): string {
  if (value === null || value === undefined || value === "") return MISSING;
  const n = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(n)) return MISSING;
  const abs = Math.abs(n);
  const places = abs >= 100 ? 2 : abs >= 1 ? 3 : digits;
  return `$${n.toFixed(places)}`;
}

export function count(value: number | string | null | undefined): string {
  if (value === null || value === undefined || value === "") return MISSING;
  const n = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(n)) return MISSING;
  return new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 }).format(n);
}

export function compact(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return MISSING;
  return new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 }).format(
    value,
  );
}

export function percent(part: number, whole: number): string {
  if (!whole) return MISSING;
  return `${((part / whole) * 100).toFixed(part === whole || part === 0 ? 0 : 1)}%`;
}

export function when(iso: string | null | undefined): string {
  if (!iso) return MISSING;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return MISSING;
  return d.toISOString().replace("T", " ").slice(0, 19) + " UTC";
}

export function shortId(id: string | null | undefined): string {
  return id ? id.slice(0, 8) : MISSING;
}

/** Human names for the constraint filter's exclusion codes (nexus.policy.constraints). */
export const EXCLUSIONS: { code: string; label: string }[] = [
  { code: "unknown_model", label: "Not in registry" },
  { code: "disabled", label: "Deployment disabled" },
  { code: "not_allowed_for_tenant", label: "Tenant allow-list" },
  { code: "not_allowed_for_key", label: "Key allow-list" },
  { code: "privacy_tier", label: "Privacy tier" },
  { code: "region", label: "Tenant region" },
  { code: "route_region", label: "Route region" },
  { code: "capability", label: "Capabilities" },
  { code: "context_window", label: "Context window" },
  { code: "no_price", label: "No price (cannot meter)" },
];

export function exclusionLabel(code: string): string {
  return EXCLUSIONS.find((e) => e.code === code)?.label ?? code.replaceAll("_", " ");
}
