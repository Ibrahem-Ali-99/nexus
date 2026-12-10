import Link from "next/link";
import { Logo } from "@/components/icons";

export const metadata = { title: "NEXUS console demo" };

/** The showcase has no sign-in: this page only points into the demo workspace. */
export default function ShowcaseEntry() {
  return (
    <main className="mx-auto flex min-h-screen max-w-md flex-col justify-center gap-4 px-6">
      <Logo size={36} />
      <h1 className="text-xl font-semibold">NEXUS management console</h1>
      <p className="text-sm text-graphite">
        Portfolio preview on a <span className="font-medium text-ink">Demo workspace</span> — explore routing, usage,
        budgets, reliability and evaluations with recorded demonstration data.
      </p>
      <Link href="/" className="w-fit rounded-md bg-signal px-4 py-1.5 text-sm font-semibold text-sheet hover:bg-signal-strong">
        Open demo workspace
      </Link>
    </main>
  );
}