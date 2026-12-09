"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useState } from "react";
import { NAV } from "@/lib/nav";

export function Sidebar({ tenant, operator }: { tenant: string | null; operator: boolean }) {
  const path = usePathname();
  // Below lg the navigation folds behind a button so content is on the first screen.
  // Remembering the path it was opened on closes it again after navigating.
  const [openOn, setOpenOn] = useState<string | null>(null);
  const open = openOn === path;
  return (
    <>
    <button
      type="button"
      aria-expanded={open}
      aria-controls="console-nav"
      onClick={() => setOpenOn(open ? null : path)}
      className="mb-2 w-full rounded-md border border-rule px-2 py-1 text-left text-sm focus-visible:outline-2 focus-visible:outline-signal lg:hidden"
    >
      Menu <span aria-hidden="true">{open ? "▴" : "▾"}</span>
    </button>
    <nav id="console-nav" aria-label="Console" className={`${open ? "flex" : "hidden"} flex-col gap-5 text-sm lg:flex`}>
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
    </>
  );
}
