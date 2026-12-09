"use client";

import { useEffect } from "react";

/** A visible, permanent notice that this is a recording, and the simulated playground: requests to
 * /api/playground are answered in the browser with a labelled, generated stream. */
export function ShowcaseBanner({ capturedAt, decision }: { capturedAt: string; decision: string | null }) {
  useEffect(() => {
    const real = window.fetch.bind(window);
    window.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/api/playground")) return real(input, init);
      return simulatedStream(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>, decision);
    };
    return () => {
      window.fetch = real;
    };
  }, [decision]);
  return (
    <div role="note" className="mb-5 rounded-lg border border-hold/40 bg-hold-wash px-3.5 py-2 text-sm">
      <span className="font-semibold">Static showcase.</span> Recorded synthetic data from {capturedAt}; there is no
      live backend. Actions and the playground are <span className="font-semibold">simulated</span> and change nothing.
    </div>
  );
}

function simulatedStream(body: Record<string, unknown>, decision: string | null): Response {
  const model = String(body.model ?? "support");
  const served = model === "support" ? "demo/fast-eu" : model;
  const prompt = String(body.prompt ?? "");
  const text =
    `[Simulated response] In NEXUS, this request would pass the tenant's policy checks (privacy tier, ` +
    `region, allow-list, budget) and stream from ${served}. Prompt received: ${prompt.length} characters.`;
  const words = text.split(" ");
  const encoder = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    async start(controller) {
      for (const [i, word] of words.entries()) {
        const chunk = { choices: [{ delta: { content: (i ? " " : "") + word } }] };
        controller.enqueue(encoder.encode(`data: ${JSON.stringify(chunk)}\n\n`));
        await new Promise((r) => setTimeout(r, 35));
      }
      const usage = { prompt_tokens: Math.ceil(prompt.length / 4), completion_tokens: words.length };
      controller.enqueue(encoder.encode(`data: ${JSON.stringify({ choices: [], usage })}\n\ndata: [DONE]\n\n`));
      controller.close();
    },
  });
  const headers: Record<string, string> = {
    "content-type": "text/event-stream",
    "x-nexus-model": `${served} (simulated)`,
    "x-nexus-route-reason": "simulated",
  };
  if (decision) headers["x-nexus-request-id"] = decision;
  return new Response(stream, { status: 200, headers });
}
