import Link from "next/link";
import type { ReactNode } from "react";
import { Icon, type IconName } from "@/components/icons";
import type { AdminError } from "@/lib/admin";

export function PageHeader({
  title,
  description,
  actions,
  meta,
}: {
  title: ReactNode;
  description?: ReactNode;
  actions?: ReactNode;
  meta?: ReactNode;
}) {
  return (
    <header className="mb-6 flex flex-wrap items-end justify-between gap-4">
      <div className="max-w-3xl min-w-0">
        <h1 className="text-2xl font-semibold tracking-[-0.02em] break-words">{title}</h1>
        {description ? <p className="mt-1.5 text-[15px] leading-relaxed text-graphite">{description}</p> : null}
        {meta ? <div className="mt-2.5 flex flex-wrap items-center gap-2 text-2xs text-graphite">{meta}</div> : null}
      </div>
      {actions ? <div className="flex flex-wrap items-center gap-2">{actions}</div> : null}
    </header>
  );
}

export function Panel({
  title,
  children,
  aside,
  className = "",
  flush = false,
  description,
}: {
  title?: ReactNode;
  children: ReactNode;
  aside?: ReactNode;
  className?: string;
  /** No inner padding: for tables that run edge to edge. */
  flush?: boolean;
  description?: ReactNode;
}) {
  return (
    <section className={`min-w-0 rounded-lg border border-rule bg-sheet shadow-panel ${className}`}>
      {title ? (
        <div className="flex flex-wrap items-start justify-between gap-x-3 gap-y-1 px-4 pt-3.5 pb-1">
          <div className="min-w-0">
            <h2 className="text-sm font-semibold">{title}</h2>
            {description ? <p className="mt-0.5 text-2xs text-graphite">{description}</p> : null}
          </div>
          {aside ? <div className="text-2xs text-graphite">{aside}</div> : null}
        </div>
      ) : null}
      <div className={flush ? "pt-2" : "p-4"}>{children}</div>
    </section>
  );
}

export type Tone = "pass" | "hold" | "stop" | "neutral" | "signal" | "synthetic";
const TONE: Record<Tone, { text: string; wash: string; mark: string }> = {
  pass: { text: "text-pass", wash: "bg-pass-wash", mark: "●" },
  hold: { text: "text-hold", wash: "bg-hold-wash", mark: "▲" },
  stop: { text: "text-stop", wash: "bg-stop-wash", mark: "■" },
  neutral: { text: "text-graphite", wash: "bg-raised", mark: "○" },
  signal: { text: "text-signal", wash: "bg-signal-wash", mark: "◆" },
  synthetic: { text: "text-synthetic", wash: "bg-synthetic-wash", mark: "◇" },
};

/** State is never colour alone: every badge has a shape and a word. */
export function State({ tone, children }: { tone: Tone; children: ReactNode }) {
  const t = TONE[tone];
  return (
    <span
      className={`inline-flex items-center gap-1 rounded-full px-2 py-px text-2xs font-medium whitespace-nowrap ${t.text} ${t.wash}`}
    >
      <span aria-hidden="true" className="text-[0.65rem]">
        {t.mark}
      </span>
      {children}
    </span>
  );
}

export function Stat({ label, value, note }: { label: string; value: ReactNode; note?: ReactNode }) {
  return (
    <div className="min-w-0">
      <dt className="text-2xs text-graphite">{label}</dt>
      <dd className="tabular mt-0.5 text-lg font-semibold tracking-[-0.01em]">{value}</dd>
      {note ? <dd className="text-2xs text-graphite">{note}</dd> : null}
    </div>
  );
}

/** A headline figure: large tabular value, a quiet label, optional hint and trend. */
export function Kpi({
  label,
  value,
  note,
  hint,
  delta,
  children,
  className = "",
}: {
  label: string;
  value: ReactNode;
  note?: ReactNode;
  hint?: string;
  delta?: { text: string; tone: Tone; label: string } | null;
  children?: ReactNode;
  className?: string;
}) {
  return (
    <div className={`flex min-w-0 flex-col rounded-lg border border-rule bg-sheet px-4 pt-3.5 pb-3 shadow-panel ${className}`}>
      <dt className="flex items-center gap-1.5 text-xs text-graphite">
        {label}
        {hint ? <Hint text={hint} /> : null}
      </dt>
      <dd className="mt-1.5 flex flex-wrap items-baseline gap-x-2 gap-y-1">
        <span className="tabular text-[28px] leading-none font-semibold tracking-[-0.025em]">{value}</span>
        {delta ? (
          <span className={`tabular text-2xs font-medium ${TONE[delta.tone].text}`} title={delta.label}>
            {delta.text}
            <span className="ml-1 font-normal text-faint">{delta.label.replace(/^(up|down|unchanged) against the /, "vs ")}</span>
          </span>
        ) : null}
      </dd>
      {note ? <dd className="mt-1.5 text-2xs text-graphite">{note}</dd> : null}
      {children ? <dd className="mt-auto pt-3">{children}</dd> : null}
    </div>
  );
}

/** An info icon with an accessible tooltip (focusable, described on focus and hover). */
export function Hint({ text }: { text: string }) {
  return (
    <span className="nx-tip inline-flex">
      <button type="button" aria-label={text} className="-m-1.5 inline-flex h-6 w-6 items-center justify-center rounded-full text-faint hover:text-graphite">
        <Icon name="info" size={13} />
      </button>
      <span role="tooltip" aria-hidden="true">
        {text}
      </span>
    </span>
  );
}

/** A labelled share of a whole, as a thin meter. Colour follows state, the text gives the value. */
export function Meter({ value, max, tone = "signal", label }: { value: number; max: number; tone?: Tone; label: string }) {
  const ratio = max > 0 ? Math.min(Math.max(value / max, 0), 1) : 0;
  const fill = { pass: "bg-pass", hold: "bg-hold", stop: "bg-stop", neutral: "bg-faint", signal: "bg-signal", synthetic: "bg-synthetic" }[tone];
  return (
    <div
      role="meter"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={max}
      aria-valuenow={Number(Math.min(Math.max(value, 0), max).toFixed(6))}
      aria-valuetext={`${(ratio * 100).toFixed(1)}%${value > max ? " (over the limit)" : ""}`}
      className="h-1.5 w-full overflow-hidden rounded-full bg-rule"
    >
      <div className={`h-full rounded-full ${fill}`} style={{ width: `${(ratio * 100).toFixed(2)}%` }} />
    </div>
  );
}

/** A failed or unavailable read, said plainly with what to do about it. */
export function Problem({ error, what }: { error: AdminError; what: string }) {
  const hint =
    error.status === 403
      ? "Your credential is not allowed to read this: it may need another role, or it belongs to a different tenant."
      : error.status === 503
        ? "This part of the gateway is not configured or not reachable."
        : error.status === 404
          ? "Nothing exists here yet."
          : "The admin API refused the request.";
  return (
    <div role="status" className="flex gap-3 rounded-lg border border-rule bg-sheet p-4 shadow-panel">
      <span className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-md bg-hold-wash text-hold">
        <Icon name="alert" />
      </span>
      <div className="min-w-0">
        <p className="font-medium">Could not load {what}.</p>
        <p className="mt-1 text-sm text-graphite">
          {hint}{" "}
          <span className="font-mono text-2xs break-all">
            ({error.status}: {error.detail})
          </span>
        </p>
      </div>
    </div>
  );
}

export function Empty({ children, icon = "search", action }: { children: ReactNode; icon?: IconName; action?: ReactNode }) {
  return (
    <div className="flex flex-col items-center gap-2 px-4 py-10 text-center">
      <span className="flex h-9 w-9 items-center justify-center rounded-full bg-raised text-faint ring-1 ring-rule">
        <Icon name={icon} />
      </span>
      <p className="max-w-md text-sm text-graphite">{children}</p>
      {action}
    </div>
  );
}

export function Mono({ children, title }: { children: ReactNode; title?: string }) {
  return (
    <span className="font-mono text-2xs" title={title}>
      {children}
    </span>
  );
}

/** A text link styled as a quiet action, with an arrow icon (not a typed arrow). */
export function ActionLink({ href, children }: { href: string; children: ReactNode }) {
  return (
    <Link
      href={href}
      className="group inline-flex items-center gap-1 text-sm font-medium text-signal hover:text-signal-strong"
    >
      {children}
      <Icon name="arrowRight" size={14} className="transition-transform group-hover:translate-x-0.5" />
    </Link>
  );
}

/** A segmented control made of links: each option is a URL, so it works without script. */
export function Segmented({ label, options }: { label: string; options: { href: string; text: string; active: boolean }[] }) {
  return (
    <nav aria-label={label} className="flex items-center rounded-md border border-rule bg-raised p-0.5 text-2xs">
      {options.map((o) => (
        <Link
          key={o.href}
          href={o.href}
          aria-current={o.active ? "page" : undefined}
          className={`tabular rounded-[5px] px-2.5 py-1 font-medium ${
            o.active ? "bg-sheet text-ink shadow-panel" : "text-graphite hover:text-ink"
          }`}
        >
          {o.text}
        </Link>
      ))}
    </nav>
  );
}

export function SyntheticBanner() {
  return (
    <div className="mb-5 flex flex-wrap items-center gap-x-3 gap-y-1 rounded-lg border border-synthetic/30 bg-synthetic-wash px-3.5 py-2 text-sm">
      <State tone="synthetic">Synthetic data</State>
      <span className="text-graphite">
        This tenant is the demo environment. Its traffic comes from the mock provider, the seed script
        and a generated history; none of it is a measured benchmark result.
      </span>
    </div>
  );
}
