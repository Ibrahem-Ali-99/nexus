"use client";

import { useEffect } from "react";

/** Intercepts playground requests in the static showcase and streams a locally generated response. */
export function ShowcasePlaygroundIntercept({ decision }: { decision: string | null }) {
  useEffect(() => {
    const real = window.fetch.bind(window);
    window.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/api/playground")) return real(input, init);
      return illustratedStream(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>, decision);
    };
    return () => {
      window.fetch = real;
    };
  }, [decision]);
  return null;
}

function illustratedStream(body: Record<string, unknown>, decision: string | null): Response {
  const model = String(body.model ?? "support");
  const served = model === "support" ? "demo/fast-eu" : model;
  const prompt = String(body.prompt ?? "");
  const text =
    `This playground preview shows how NEXUS would route your request after policy checks (privacy tier, ` +
    `region, allow-list and budget), then stream from ${served}. ` +
    `Prompt length: ${prompt.length} characters.`;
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
    "x-nexus-model": served,
    "x-nexus-route-reason": "constraint_ranking",
  };
  if (decision) headers["x-nexus-request-id"] = decision;
  return new Response(stream, { status: 200, headers });
}