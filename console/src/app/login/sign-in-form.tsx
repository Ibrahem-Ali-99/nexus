"use client";

import { useActionState } from "react";
import { signIn, type SignInState } from "../actions";

export function SignInForm() {
  const [state, action, pending] = useActionState<SignInState, FormData>(signIn, { error: null });
  return (
    <form action={action} className="mt-6 space-y-3">
      <label htmlFor="token" className="block text-sm font-medium">
        Admin credential
      </label>
      <input
        id="token"
        name="token"
        type="password"
        autoComplete="off"
        spellCheck={false}
        required
        aria-describedby={state.error ? "token-error" : undefined}
        aria-invalid={state.error ? true : undefined}
        className="w-full rounded-md border px-3 py-2 font-mono text-sm"
      />
      {state.error ? (
        <p id="token-error" role="alert" className="text-sm text-stop">
          {state.error}
        </p>
      ) : null}
      <button
        type="submit"
        disabled={pending}
        className="w-full rounded-md bg-signal px-4 py-2 text-sm font-semibold text-sheet hover:bg-signal-strong disabled:opacity-60"
      >
        {pending ? "Signing in…" : "Sign in"}
      </button>
    </form>
  );
}
