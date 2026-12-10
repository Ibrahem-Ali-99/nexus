import type { Metadata } from "next";
import { Logo } from "@/components/icons";
import { publicDemo } from "@/lib/demo";
import { DemoEntry } from "./demo-entry";
import { SignInForm } from "./sign-in-form";

export const metadata: Metadata = { title: "Sign in" };

export default async function LoginPage({
  searchParams,
}: {
  searchParams: Promise<{ expired?: string }>;
}) {
  const { expired } = await searchParams;
  const demo = publicDemo();
  return (
    <main className="grid min-h-screen lg:grid-cols-[minmax(0,1fr)_minmax(0,1.1fr)]">
      <section className="flex items-center justify-center px-6 py-12">
        <div className="w-full max-w-sm">
          <div className="flex items-center gap-2.5">
            <Logo size={30} />
            <span className="text-base font-semibold tracking-[0.08em]">NEXUS</span>
          </div>
          {demo ? (
            <>
              <h1 className="mt-10 text-2xl font-semibold tracking-[-0.02em]">Explore the NEXUS console</h1>
              <p className="mt-2 text-graphite">
                Open a read-only <span className="font-medium text-ink">Demo workspace</span> with sample routing,
                usage and reliability data. Try the playground with approved demonstration models.
              </p>
            </>
          ) : (
            <>
              <h1 className="mt-10 text-2xl font-semibold tracking-[-0.02em]">Sign in to the console</h1>
              <p className="mt-2 text-graphite">
                Paste an admin credential issued with <code className="font-mono text-2xs">POST /admin/v1/credentials</code>.
                It is kept encrypted on the console server and never reaches this browser&apos;s
                storage or scripts.
              </p>
            </>
          )}
          {expired ? (
            <p role="status" className="mt-4 rounded-md bg-hold-wash px-3 py-2 text-sm text-ink">
              Your session ended. Sign in again to continue.
            </p>
          ) : null}
          {demo ? <DemoEntry /> : <SignInForm />}
        </div>
      </section>
      <aside aria-hidden="true" className="relative hidden overflow-hidden border-l border-rule bg-sheet lg:flex lg:items-center lg:justify-center">
        <Switchyard />
      </aside>
    </main>
  );
}

/** The identity's illustration: requests entering on the left, constraint signals removing
 * tracks, one track chosen. Decorative only. */
function Switchyard() {
  const tracks = [70, 130, 190, 250, 310];
  return (
    <div className="w-full max-w-lg px-10">
      <svg viewBox="0 0 480 380" className="w-full" fill="none">
        {tracks.map((y, i) => {
          const stop = i === 1 ? 210 : i === 4 ? 300 : null;
          const chosen = i === 2;
          return (
            <g key={y}>
              <path
                d={`M20 190 C 90 190, 100 ${y}, 160 ${y} L ${stop ?? 440} ${y}`}
                stroke={chosen ? "var(--signal)" : stop ? "var(--rule-strong)" : "var(--faint)"}
                strokeWidth={chosen ? 3 : 1.5}
                strokeDasharray={stop ? undefined : chosen ? undefined : "0"}
              />
              {[210, 300, 380].map((x) =>
                stop === null || x < stop ? <circle key={x} cx={x} cy={y} r="4" fill="var(--sheet)" stroke={chosen ? "var(--signal)" : "var(--faint)"} strokeWidth="1.5" /> : null,
              )}
              {stop ? <rect x={stop - 6} y={y - 6} width="12" height="12" rx="2" transform={`rotate(45 ${stop} ${y})`} fill="var(--stop-wash)" stroke="var(--stop)" strokeWidth="1.5" /> : null}
              {chosen ? <circle cx="440" cy={y} r="7" fill="var(--signal)" /> : null}
            </g>
          );
        })}
        <circle cx="20" cy="190" r="6" fill="var(--ink)" />
      </svg>
      <p className="mt-8 text-lg font-semibold tracking-[-0.01em]">Every request, routed within policy.</p>
      <p className="mt-2 max-w-md text-sm leading-relaxed text-graphite">
        Constraints remove what a tenant may not use; ranking picks among the rest; every decision is
        recorded with its reasons.
      </p>
    </div>
  );
}
