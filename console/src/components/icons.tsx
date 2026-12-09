/** A small, consistent line icon set (16 px grid, 1.5 stroke, round joins). Drawn here so the
 * console needs no icon dependency. Icons are decorative: the label beside them names the item. */
const PATHS = {
  overview: "M2.5 2.5h4.5v5.5H2.5zM9 2.5h4.5v3H9zM9 7.5h4.5v6H9zM2.5 10h4.5v3.5H2.5z",
  playground: "M3 3.5h10v7H8l-3 2.5v-2.5H3z",
  models: "M8 2 13.5 5 8 8 2.5 5zM2.5 8 8 11l5.5-3M2.5 11 8 14l5.5-3",
  routes: "M2 4h4.5l3 8H14M2 12h4.5l1.2-3.2M11.5 2 14 4l-2.5 2M11.5 10 14 12l-2.5 2M9.5 4H14",
  decisions: "M2.5 3h11l-4.2 5v4.5l-2.6 1.3V8z",
  shadow: "M2.5 8s2-4.5 5.5-4.5S13.5 8 13.5 8 11.5 12.5 8 12.5 2.5 8 2.5 8zM8 6a2 2 0 1 0 0 4 2 2 0 0 0 0-4z",
  usage: "M2.5 13.5h11M4 11V7.5M7 11V4.5M10 11V8M13 11V6",
  budgets: "M2.5 4.5h11v8h-11zM2.5 7h11M10.5 10h1.5",
  reliability: "M1.5 8.5h2.8l1.7-4 3 7.5 1.8-3.5h3.7",
  platform: "M2.5 3h11v4h-11zM2.5 9h11v4h-11zM5 5h.01M5 11h.01",
  evaluations: "M6 2.5h4M6.5 2.5v4L3 12.6a.9.9 0 0 0 .8 1.4h8.4a.9.9 0 0 0 .8-1.4L9.5 6.5v-4M4.8 10h6.4",
  tenant: "M2.5 13.5V4.5L8 2.5v11M8 6h5.5v7.5M4.5 6.5h1.5M4.5 9h1.5M10 8.5h1.5M10 11h1.5M1.5 13.5h13",
  tenants: "M1.5 13.5V6.5L5 5v8.5M5 7.5h4v6M9 4.5 14.5 3v10.5M1 13.5h14",
  access: "M10 2.5a3.5 3.5 0 1 1-2.6 5.8L3 12.8V14.5H5v-1.5h1.5v-1.5H8l.4-.4A3.5 3.5 0 0 1 10 2.5zM11 5.5h.01",
  audit: "M4 2.5h6l2.5 2.5v8.5H4zM9.5 2.5V5.5H12.5M6 8.5h4M6 11h4",
  menu: "M2.5 4.5h11M2.5 8h11M2.5 11.5h11",
  close: "M3.5 3.5l9 9M12.5 3.5l-9 9",
  sun: "M8 5.2a2.8 2.8 0 1 0 0 5.6 2.8 2.8 0 0 0 0-5.6zM8 1.5v1.3M8 13.2v1.3M1.5 8h1.3M13.2 8h1.3M3.4 3.4l.9.9M11.7 11.7l.9.9M3.4 12.6l.9-.9M11.7 4.3l.9-.9",
  moon: "M13 9.6A5.5 5.5 0 0 1 6.4 3a5.5 5.5 0 1 0 6.6 6.6z",
  system: "M2 3h12v8H2zM5.5 14h5M8 11v3",
  signout: "M6 2.5H3v11h3M10 5l3 3-3 3M13 8H6.5",
  info: "M8 1.8a6.2 6.2 0 1 0 0 12.4A6.2 6.2 0 0 0 8 1.8zM8 7.2v4M8 4.9h.01",
  arrowRight: "M3 8h10M9 4l4 4-4 4",
  arrowLeft: "M13 8H3M7 4 3 8l4 4",
  check: "M3 8.5 6.5 12 13 4.5",
  alert: "M8 2 14.5 13.5h-13zM8 6.5v3M8 11.5h.01",
  search: "M7 2.5a4.5 4.5 0 1 0 0 9 4.5 4.5 0 0 0 0-9zM10.3 10.3 14 14",
  spark: "M8 1.5 9.4 6.6 14.5 8 9.4 9.4 8 14.5 6.6 9.4 1.5 8l5.1-1.4z",
  lock: "M4 7h8v7H4zM5.5 7V5a2.5 2.5 0 0 1 5 0v2",
} as const;

export type IconName = keyof typeof PATHS;

export function Icon({ name, size = 16, className = "" }: { name: IconName; size?: number; className?: string }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
      className={`shrink-0 ${className}`}
    >
      <path d={PATHS[name]} />
    </svg>
  );
}

/** The NEXUS mark: two tracks joined by a switch, read as an N. The node is the routing
 * decision, drawn in the accent. */
export function Logo({ size = 24 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" aria-hidden="true" focusable="false">
      <rect x="0.75" y="0.75" width="22.5" height="22.5" rx="6" fill="var(--ink)" />
      <path d="M7 17.5V6.5l10 11V6.5" stroke="var(--paper)" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" />
      <circle cx="12" cy="12" r="2.4" fill="var(--signal)" stroke="var(--ink)" strokeWidth="1.2" />
    </svg>
  );
}
