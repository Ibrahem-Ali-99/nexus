"use client";

import { useActionState } from "react";
import { startDemo, type SignInState } from "../actions";

export function DemoEntry() {
  const [state, action, pending] = useActionState<SignInState>(startDemo, { error: null });
  return (
    <form action={action} className="mt-6 space-y-3">
      {state.error ? (
        <p role="alert" className="text-sm text-stop">
          {state.error}
        </p>
      ) : null}
      <button
        type="submit"
        disabled={pending}
        className="w-full rounded-md bg-signal px-4 py-2 text-sm font-semibold text-sheet hover:bg-signal-strong disabled:opacity-60"
      >
        {pending ? "Opening the demo…" : "Explore the demo"}
      </button>
      <p className="text-2xs leading-relaxed text-faint">
        Your session lasts an hour and is yours alone. Changes are disabled; the demo data is reset
        regularly.
      </p>
    </form>
  );
}
