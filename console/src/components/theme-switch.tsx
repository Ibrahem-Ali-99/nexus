"use client";

import { useState } from "react";
import { Icon, type IconName } from "@/components/icons";

export type ThemeChoice = "system" | "light" | "dark";

const OPTIONS: { value: ThemeChoice; label: string; icon: IconName }[] = [
  { value: "system", label: "System theme", icon: "system" },
  { value: "light", label: "Light theme", icon: "sun" },
  { value: "dark", label: "Dark theme", icon: "moon" },
];

/** Applies the theme at once: the stamp on <html> switches the CSS tokens, and the cookie lets
 * the server render the next page with the same stamp (no flash). "System" removes the stamp,
 * so the CSS media query follows the operating system, including changes while open. */
export function applyTheme(choice: ThemeChoice): void {
  const root = document.documentElement;
  const secure = location.protocol === "https:" ? "; secure" : "";
  if (choice === "system") {
    delete root.dataset.theme;
    document.cookie = `nx_theme=system; path=/; max-age=31536000; samesite=strict${secure}`;
  } else {
    root.dataset.theme = choice;
    document.cookie = `nx_theme=${choice}; path=/; max-age=31536000; samesite=strict${secure}`;
  }
}

export function ThemeSwitch({ initial }: { initial: ThemeChoice }) {
  const [choice, setChoice] = useState<ThemeChoice>(initial);
  return (
    <div role="radiogroup" aria-label="Theme" className="flex items-center rounded-md border border-rule bg-raised p-0.5">
      {OPTIONS.map((o) => {
        const selected = o.value === choice;
        return (
          <span key={o.value} className="nx-tip">
            <button
              type="button"
              role="radio"
              aria-checked={selected}
              aria-label={o.label}
              onClick={() => {
                setChoice(o.value);
                applyTheme(o.value);
              }}
              onKeyDown={(e) => {
                if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
                e.preventDefault();
                const i = OPTIONS.findIndex((x) => x.value === choice);
                const next = OPTIONS[(i + (e.key === "ArrowRight" ? 1 : OPTIONS.length - 1)) % OPTIONS.length]!;
                setChoice(next.value);
                applyTheme(next.value);
                (e.currentTarget.parentElement?.parentElement?.querySelector(`[aria-label="${next.label}"]`) as HTMLElement | null)?.focus();
              }}
              tabIndex={selected ? 0 : -1}
              className={`flex h-6 w-7 items-center justify-center rounded-[5px] ${
                selected ? "bg-sheet text-ink shadow-panel" : "text-faint hover:text-ink"
              }`}
            >
              <Icon name={o.icon} size={14} />
            </button>
            <span role="tooltip" aria-hidden="true">{o.label}</span>
          </span>
        );
      })}
    </div>
  );
}
