export type NavItem = { label: string; href: string; scope: "tenant" | "platform"; operatorOnly?: boolean };
export type NavGroup = { label: string; items: NavItem[] };

/** Grouped by the question a user is asking (docs/FRONTEND_SPEC.md §3). Tenant pages are
 * relative to /t/<tenant>. */
export const NAV: NavGroup[] = [
  { label: "Overview", items: [{ label: "Overview", href: "", scope: "tenant" }] },
  { label: "Try", items: [{ label: "Playground", href: "/playground", scope: "tenant" }] },
  {
    label: "Route",
    items: [
      { label: "Models", href: "/models", scope: "tenant" },
      { label: "Routing policies", href: "/routes", scope: "tenant" },
      { label: "Decisions", href: "/decisions", scope: "tenant" },
      { label: "Shadow policies", href: "/shadow", scope: "tenant" },
    ],
  },
  {
    label: "Spend",
    items: [
      { label: "Usage and cost", href: "/usage", scope: "tenant" },
      { label: "Budgets and limits", href: "/budgets", scope: "tenant" },
    ],
  },
  {
    label: "Operate",
    items: [
      { label: "Reliability", href: "/reliability", scope: "tenant" },
      { label: "Platform health", href: "/platform", scope: "platform", operatorOnly: true },
    ],
  },
  {
    label: "Evaluate",
    items: [{ label: "Experiments", href: "/evaluations", scope: "platform", operatorOnly: true }],
  },
  {
    label: "Govern",
    items: [
      { label: "Tenant and projects", href: "/tenant", scope: "tenant" },
      { label: "Tenants", href: "/tenants", scope: "platform", operatorOnly: true },
      { label: "Access", href: "/access", scope: "tenant" },
      { label: "Audit trail", href: "/audit", scope: "tenant" },
    ],
  },
];

/** Synthetic demo tenants are named "demo" or "demo-…" (scripts/seed_demo.py creates demo-synthetic). */
export function isSynthetic(name: string | undefined): boolean {
  const n = name?.toLowerCase() ?? "";
  return n === "demo" || n.startsWith("demo-");
}
