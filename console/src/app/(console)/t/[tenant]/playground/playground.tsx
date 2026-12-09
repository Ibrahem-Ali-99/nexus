"use client";

import Link from "next/link";
import { useRef, useState } from "react";

type Meta = { requestId: string | null; model: string | null; reason: string | null; usage: { prompt_tokens: number; completion_tokens: number } | null };

/** Reads the gateway's server-sent events and appends content deltas as they arrive. */
export function Playground({ tenant, targets }: { tenant: string; targets: { value: string; label: string }[] }) {
  const [output, setOutput] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [meta, setMeta] = useState<Meta | null>(null);
  const [busy, setBusy] = useState(false);
  const abort = useRef<AbortController | null>(null);

  async function send(form: FormData) {
    setOutput("");
    setError(null);
    setMeta(null);
    setBusy(true);
    abort.current = new AbortController();
    try {
      const response = await fetch("/api/playground", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          tenant,
          model: form.get("model"),
          prompt: form.get("prompt"),
          classification: form.get("classification") || null,
          max_tokens: Number(form.get("max_tokens")),
        }),
        signal: abort.current.signal,
      });
      const head: Meta = {
        requestId: response.headers.get("x-nexus-request-id"),
        model: response.headers.get("x-nexus-model"),
        reason: response.headers.get("x-nexus-route-reason"),
        usage: null,
      };
      setMeta(head);
      if (!response.ok || !response.body) {
        const text = await response.text();
        let message = text;
        try {
          const parsed = JSON.parse(text);
          message = parsed?.error?.message ?? parsed?.error ?? text;
        } catch {
          /* plain text */
        }
        setError(`${response.status}: ${message}`);
        return;
      }
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const events = buffer.split("\n\n");
        buffer = events.pop() ?? "";
        for (const event of events) {
          const data = event.split("\n").filter((l) => l.startsWith("data:")).map((l) => l.slice(5).trim()).join("");
          if (!data || data === "[DONE]") continue;
          const chunk = JSON.parse(data);
          if (chunk.error) setError(chunk.error.message ?? "the stream ended with an error");
          const delta = chunk.choices?.[0]?.delta?.content;
          if (typeof delta === "string") setOutput((o) => o + delta);
          if (chunk.usage) setMeta((m) => (m ? { ...m, usage: chunk.usage } : m));
        }
      }
    } catch (e) {
      if ((e as Error).name !== "AbortError") setError("The request failed before the gateway answered.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
      <form action={send} className="space-y-3 rounded-md border border-rule bg-sheet p-4">
        <div className="flex flex-wrap gap-3">
          <label className="flex min-w-52 flex-1 flex-col gap-1 text-sm">
            <span className="text-2xs text-graphite">Model or route</span>
            <select name="model" className="rounded-md border border-rule bg-sheet px-2 py-1">
              {targets.map((t) => <option key={t.value} value={t.value}>{t.label}</option>)}
            </select>
          </label>
          <label className="flex flex-col gap-1 text-sm">
            <span className="text-2xs text-graphite">Data classification</span>
            <select name="classification" className="rounded-md border border-rule bg-sheet px-2 py-1">
              <option value="">Tenant default</option>
              <option value="public">public</option>
              <option value="zdr">zdr</option>
              <option value="restricted">restricted</option>
            </select>
          </label>
          <label className="flex flex-col gap-1 text-sm">
            <span className="text-2xs text-graphite">Max tokens</span>
            <input name="max_tokens" type="number" min={1} max={512} defaultValue={64} className="w-24 rounded-md border border-rule bg-sheet px-2 py-1" />
          </label>
        </div>
        <label className="flex flex-col gap-1 text-sm">
          <span className="text-2xs text-graphite">Prompt</span>
          <textarea name="prompt" required maxLength={4000} rows={6} defaultValue="Summarise the refund policy in one sentence." className="rounded-md border border-rule bg-sheet px-3 py-2" />
        </label>
        <div className="flex gap-2">
          <button type="submit" disabled={busy} className="rounded-md bg-signal px-4 py-1.5 text-sm font-semibold text-sheet disabled:opacity-60">{busy ? "Streaming…" : "Send request"}</button>
          {busy ? <button type="button" onClick={() => abort.current?.abort()} className="rounded-md border border-rule px-3 py-1.5 text-sm">Stop</button> : null}
        </div>
      </form>
      <section aria-label="Response" className="rounded-md border border-rule bg-sheet p-4">
        <h2 className="mb-2 text-sm font-semibold">Response</h2>
        <output aria-busy={busy} className="block min-h-24 whitespace-pre-wrap rounded-md bg-paper p-3 font-mono text-xs">{output || (busy ? "" : "Nothing sent yet.")}</output>
        <p role="status" className="sr-only">{busy ? "Streaming the response" : output ? "Response complete" : ""}</p>
        {error ? <p role="alert" className="mt-2 text-sm text-stop">{error}</p> : null}
        {meta ? (
          <dl className="mt-3 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs">
            <dt className="text-graphite">Served by</dt><dd className="font-mono">{meta.model ?? "—"}</dd>
            <dt className="text-graphite">Reason</dt><dd className="font-mono">{meta.reason ?? "—"}</dd>
            <dt className="text-graphite">Tokens</dt><dd>{meta.usage ? `${meta.usage.prompt_tokens} in, ${meta.usage.completion_tokens} out` : "—"}</dd>
            {meta.requestId ? (<><dt className="text-graphite">Decision</dt><dd><Link className="text-signal underline-offset-2 hover:underline" href={`/t/${tenant}/decisions/${meta.requestId}`}>Why this model</Link></dd></>) : null}
          </dl>
        ) : null}
      </section>
    </div>
  );
}
