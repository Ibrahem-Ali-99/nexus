import Link from "next/link";
import { Logo } from "@/components/icons";

export const metadata = { title: "Static showcase" };

/** The showcase has no sign-in: this page only points into it. */
export default function ShowcaseEntry() {
  return (
    <main className="mx-auto flex min-h-screen max-w-md flex-col justify-center gap-4 px-6">
      <Logo size={36} />
      <h1 className="text-xl font-semibold">NEXUS console, static showcase</h1>
      <p className="text-sm text-graphite">
        A static copy of the console with recorded synthetic data. There is no backend and no sign-in; actions and the
        playground are simulated.
      </p>
      <Link href="/" className="w-fit rounded-md bg-signal px-4 py-1.5 text-sm font-semibold text-sheet">
        Open the showcase
      </Link>
    </main>
  );
}
