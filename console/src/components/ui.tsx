import type { ReactNode } from "react";
import type { AdminError } from "@/lib/admin";

export function PageHeader({
  title,
  description,
  actions,
}: {
  title: string;
  description?: ReactNode;
  actions?: ReactNode;
}) {
  return (
    <header className="mb-5 flex flex-wrap items-end justify-between gap-3 border-b border-rule pb-4">
      <div className="max-w-3xl">
        <h1 className="text-xl font-semibold tracking-tight">{title}</h1>
        {description ? <p className="mt-1 text-graphite">{description}</p> : null}
      </div>
      {actions ? <div className="flex items-center gap-2">{actions}</div> : null}
    </header>
  );
}

export function Panel({
  title,
  children,
  aside,
  className = "",
}: {
  title?: string;
  children: ReactNode;
  aside?: ReactNode;
  className?: string;
}) {
  return (
    <section className={`rounded-md border border-rule bg-sheet ${className}`}>
      {title ? (
        <div className="flex items-baseline justify-between gap-3 border-b border-rule px-4 py-2.5">
          <h2 className="text-sm font-semibold">{title}</h2>
          {aside ? <div className="text-2xs text-graphite">{aside}</div> : null}
        </div>
      ) : null}
      <div className="p-4">{children}</div>
    </section>
  );
}

type Tone = "pass" | "hold" | "stop" | "neutral" | "signal" | "synthetic";
const TONE: Record<Tone, { text: string; mark: string }> = {
  pass: { text: "text-pass", mark: "●" },
  hold: { text: "text-hold", mark: "▲" },
  stop: { text: "text-stop", mark: "■" },
  neutral: { text: "text-graphite", mark: "○" },
  signal: { text: "text-signal", mark: "◆" },
  synthetic: { text: "text-synthetic", mark: "◇" },
};

/** State is never colour alone: every badge has a shape and a word. */
export function State({ tone, children }: { tone: Tone; children: ReactNode }) {
  const t = TONE[tone];
  return (
    <span className={`inline-flex items-center gap-1 whitespace-nowrap text-xs font-medium ${t.text}`}>
      <span aria-hidden="true">{t.mark}</span>
      {children}
    </span>
  );
}

export function Stat({ label, value, note }: { label: string; value: ReactNode; note?: ReactNode }) {
  return (
    <div className="min-w-0">
      <dt className="text-xs text-graphite">{label}</dt>
      <dd className="tabular mt-0.5 text-lg font-semibold">{value}</dd>
      {note ? <dd className="text-2xs text-graphite">{note}</dd> : null}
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
    <div role="status" className="rounded-md border border-rule border-l-4 border-l-hold bg-sheet p-4">
      <p className="font-medium">Could not load {what}.</p>
      <p className="mt-1 text-sm text-graphite">
        {hint} <span className="font-mono text-2xs">({error.status}: {error.detail})</span>
      </p>
    </div>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <p className="py-6 text-center text-sm text-graphite">{children}</p>;
}

export function Mono({ children, title }: { children: ReactNode; title?: string }) {
  return (
    <span className="font-mono text-2xs" title={title}>
      {children}
    </span>
  );
}

export function SyntheticBanner() {
  return (
    <p className="mb-4 rounded-md border border-synthetic/40 bg-sheet px-3 py-2 text-sm">
      <State tone="synthetic">Synthetic data</State>{" "}
      <span className="text-graphite">
        This tenant is the demo environment. Its traffic comes from the mock provider and the
        seed script; none of it is a measured benchmark result.
      </span>
    </p>
  );
}
