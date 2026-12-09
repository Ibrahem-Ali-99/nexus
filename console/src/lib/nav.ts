import type { IconName } from "@/components/icons";

export type NavItem = {
  label: string;
  href: string;
  scope: "tenant" | "platform";
  icon: IconName;
  operatorOnly?: boolean;
};
export type NavGroup = { label: string; items: NavItem[] };

/** Grouped by the question a user is asking (docs/FRONTEND_SPEC.md §3). Tenant pages are
 * relative to /t/<tenant>. */
export const NAV: NavGroup[] = [
  { label: "Overview", items: [{ label: "Overview", icon: "overview", href: "", scope: "tenant" }] },
  { label: "Try", items: [{ label: "Playground", icon: "playground", href: "/playground", scope: "tenant" }] },
  {
    label: "Route",
    items: [
      { label: "Models", icon: "models", href: "/models", scope: "tenant" },
      { label: "Routing policies", icon: "routes", href: "/routes", scope: "tenant" },
      { label: "Decisions", icon: "decisions", href: "/decisions", scope: "tenant" },
      { label: "Shadow policies", icon: "shadow", href: "/shadow", scope: "tenant" },
    ],
  },
  {
    label: "Spend",
    items: [
      { label: "Usage and cost", icon: "usage", href: "/usage", scope: "tenant" },
      { label: "Budgets and limits", icon: "budgets", href: "/budgets", scope: "tenant" },
    ],
  },
  {
    label: "Operate",
    items: [
      { label: "Reliability", icon: "reliability", href: "/reliability", scope: "tenant" },
      { label: "Platform health", icon: "platform", href: "/platform", scope: "platform", operatorOnly: true },
    ],
  },
  {
    label: "Evaluate",
    items: [{ label: "Experiments", icon: "evaluations", href: "/evaluations", scope: "platform", operatorOnly: true }],
  },
  {
    label: "Govern",
    items: [
      { label: "Tenant and projects", icon: "tenant", href: "/tenant", scope: "tenant" },
      { label: "Tenants", icon: "tenants", href: "/tenants", scope: "platform", operatorOnly: true },
      { label: "Access", icon: "access", href: "/access", scope: "tenant" },
      { label: "Audit trail", icon: "audit", href: "/audit", scope: "tenant" },
    ],
  },
];

/** Synthetic demo tenants are named "demo" or "demo-…" (scripts/seed_demo.py creates demo-synthetic). */
export function isSynthetic(name: string | undefined): boolean {
  const n = name?.toLowerCase() ?? "";
  return n === "demo" || n.startsWith("demo-");
}
