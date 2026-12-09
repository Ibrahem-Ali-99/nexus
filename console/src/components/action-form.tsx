"use client";

import { useActionState, type ReactNode } from "react";
import type { ActionState } from "@/lib/mutations";

type Action = (state: ActionState, form: FormData) => Promise<ActionState>;

/** A form bound to a server action, with its result announced to assistive technology. */
export function ActionForm({
  action,
  children,
  submit,
  tone = "signal",
  confirm,
  className = "",
}: {
  action: Action;
  children?: ReactNode;
  submit: string;
  tone?: "signal" | "stop" | "plain";
  confirm?: string;
  className?: string;
}) {
  const [state, run, pending] = useActionState<ActionState, FormData>(action, { ok: true, message: null });
  const style =
    tone === "stop"
      ? "border border-stop text-stop hover:bg-stop/10"
      : tone === "plain"
        ? "border border-rule-strong bg-sheet hover:bg-raised"
        : "bg-signal text-sheet hover:bg-signal-strong";
  return (
    <form
      action={run}
      className={`flex flex-wrap items-end gap-2 ${className}`}
      onSubmit={(event) => {
        if (confirm && !window.confirm(confirm)) event.preventDefault();
      }}
    >
      {children}
      <button type="submit" disabled={pending} className={`rounded-md px-3 py-1.5 text-sm font-medium disabled:opacity-60 ${style}`}>
        {pending ? "Working…" : submit}
      </button>
      <p role="status" aria-live="polite" className={`basis-full text-sm ${state.ok ? "text-pass" : "text-stop"}`}>
        {state.message}
      </p>
    </form>
  );
}
