import type { Metadata } from "next";
import { SignInForm } from "./sign-in-form";

export const metadata: Metadata = { title: "Sign in" };

export default async function LoginPage({
  searchParams,
}: {
  searchParams: Promise<{ expired?: string }>;
}) {
  const { expired } = await searchParams;
  return (
    <main className="grid min-h-screen place-items-center px-6">
      <div className="w-full max-w-md">
        <Mark />
        <h1 className="mt-8 text-xl font-semibold">Sign in to the NEXUS console</h1>
        <p className="mt-2 text-graphite">
          Paste an admin credential issued with <code className="font-mono text-xs">POST /admin/v1/credentials</code>.
          It is kept encrypted on the console server and never reaches this browser&apos;s
          storage or scripts.
        </p>
        {expired ? (
          <p role="status" className="mt-4 border-l-2 border-hold pl-3 text-sm">
            Your session ended. Sign in again to continue.
          </p>
        ) : null}
        <SignInForm />
      </div>
    </main>
  );
}

function Mark() {
  return (
    <div className="flex items-center gap-3" aria-hidden="true">
      <svg width="28" height="28" viewBox="0 0 28 28" fill="none">
        <path d="M2 8h10l6 12h8" stroke="var(--signal)" strokeWidth="2.5" />
        <path d="M2 20h10l3-6" stroke="var(--graphite)" strokeWidth="2.5" />
        <circle cx="12" cy="8" r="2.5" fill="var(--signal)" />
      </svg>
      <span className="text-lg font-semibold tracking-tight">NEXUS</span>
    </div>
  );
}
