"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { NAV } from "@/lib/nav";

export function Sidebar({ tenant, operator }: { tenant: string | null; operator: boolean }) {
  const path = usePathname();
  return (
    <nav aria-label="Console" className="flex flex-col gap-5 text-sm">
      {NAV.map((group) => {
        const items = group.items.filter(
          (item) => (operator || !item.operatorOnly) && (item.scope === "platform" || tenant),
        );
        if (!items.length) return null;
        return (
          <div key={group.label}>
            <p className="mb-1 px-2 text-2xs font-medium text-graphite">{group.label}</p>
            <ul>
              {items.map((item) => {
                const href = item.scope === "tenant" ? `/t/${tenant}${item.href}` : item.href;
                const active =
                  item.href === "" ? path === href : path === href || path.startsWith(`${href}/`);
                return (
                  <li key={item.label}>
                    <Link
                      href={href}
                      aria-current={active ? "page" : undefined}
                      className={`block rounded-md px-2 py-1 ${
                        active
                          ? "bg-signal-wash font-semibold text-signal"
                          : "text-ink hover:bg-signal-wash/60"
                      }`}
                    >
                      {item.label}
                    </Link>
                  </li>
                );
              })}
            </ul>
          </div>
        );
      })}
    </nav>
  );
}
