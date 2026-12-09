"use client";

/** Errors from the console layout itself (the (console) boundary sits inside that layout). */
export default function RootError({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
  return (
    <main id="main" role="alert" className="mx-auto max-w-xl px-6 py-10">
      <h1 className="text-xl font-semibold">This page could not be shown</h1>
      <p className="mt-2 text-graphite">
        The console server hit an unexpected error. Details are in the console server log
        {error.digest ? (
          <>
            {" "}under reference <code className="font-mono text-ink">{error.digest}</code>
          </>
        ) : null}
        .
      </p>
      <button type="button" onClick={reset} className="mt-4 rounded-md bg-signal px-3 py-1.5 text-sm font-medium text-white focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-signal">
        Try again
      </button>
    </main>
  );
}
