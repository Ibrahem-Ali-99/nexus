"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { Icon } from "@/components/icons";
import { NAV } from "@/lib/nav";

/**
 * Escape dismisses any open tooltip (WCAG 1.4.13); it shows again once the pointer or focus
 * leaves and returns. Mounted once, with the console's navigation.
 */
function useTooltipDismissal(): void {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      document.querySelectorAll(".nx-tip:hover, .nx-tip:focus-within").forEach((t) => t.setAttribute("data-dismissed", ""));
    };
    const reset = (e: Event) => {
      const tip = (e.target as Element | null)?.closest?.(".nx-tip");
      tip?.removeAttribute("data-dismissed");
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("mouseout", reset);
    document.addEventListener("focusout", reset);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("mouseout", reset);
      document.removeEventListener("focusout", reset);
    };
  }, []);
}

export function Sidebar({ tenant, operator }: { tenant: string | null; operator: boolean }) {
  const path = usePathname();
  // Below lg the navigation folds behind a button so content is on the first screen.
  // Remembering the path it was opened on closes it again after navigating.
  const [openOn, setOpenOn] = useState<string | null>(null);
  const open = openOn === path;
  const button = useRef<HTMLButtonElement>(null);
  useTooltipDismissal();
  return (
    <>
      <button
        ref={button}
        type="button"
        aria-expanded={open}
        aria-controls="console-nav"
        onClick={() => setOpenOn(open ? null : path)}
        className="mb-2 flex w-full items-center gap-2 rounded-md border border-rule bg-raised px-2.5 py-1.5 text-left text-sm font-medium hover:border-rule-strong lg:hidden"
      >
        <Icon name={open ? "close" : "menu"} />
        Menu
      </button>
      <nav
        id="console-nav"
        aria-label="Console"
        onKeyDown={(e) => {
          if (e.key === "Escape" && open) {
            setOpenOn(null);
            button.current?.focus();
          }
        }}
        className={`${open ? "flex" : "hidden"} flex-col gap-4 text-sm lg:flex`}
      >
        {NAV.map((group) => {
          const items = group.items.filter(
            (item) => (operator || !item.operatorOnly) && (item.scope === "platform" || tenant),
          );
          if (!items.length) return null;
          return (
            <div key={group.label}>
              <p className="mb-1 px-2.5 text-2xs font-medium text-faint">{group.label}</p>
              <ul className="space-y-px">
                {items.map((item) => {
                  const href = item.scope === "tenant" ? `/t/${tenant}${item.href}` : item.href;
                  const active =
                    item.href === "" ? path === href : path === href || path.startsWith(`${href}/`);
                  return (
                    <li key={item.label}>
                      <Link
                        href={href}
                        aria-current={active ? "page" : undefined}
                        className={`group relative flex items-center gap-2.5 rounded-md px-2.5 py-[7px] transition-colors ${
                          active
                            ? "bg-signal-wash font-medium text-ink"
                            : "text-graphite hover:bg-raised hover:text-ink"
                        }`}
                      >
                        {active ? (
                          <span aria-hidden="true" className="absolute top-1.5 bottom-1.5 -left-3 w-[3px] rounded-r bg-signal" />
                        ) : null}
                        <Icon
                          name={item.icon}
                          className={active ? "text-signal" : "text-faint transition-colors group-hover:text-graphite"}
                        />
                        <span className="truncate">{item.label}</span>
                        {item.operatorOnly ? (
                          <span className="nx-tip ml-auto" data-side="right">
                            <Icon name="lock" size={12} className="text-faint" />
                            <span role="tooltip">Operators only</span>
                          </span>
                        ) : null}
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
