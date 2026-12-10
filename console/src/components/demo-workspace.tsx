"use client";

import { Icon } from "@/components/icons";
import { State } from "@/components/ui";

export type DemoWorkspaceVariant = "hosted-viewer" | "hosted" | "showcase";

function disclosure(variant: DemoWorkspaceVariant, snapshotDate?: string): string[] {
  if (variant === "showcase") {
    return [
      "Static portfolio preview of the NEXUS management console.",
      snapshotDate ? `Workspace data was captured on ${snapshotDate}.` : "Workspace data is a fixed snapshot.",
      "Charts, tables and routing views reflect that recorded state; date filters and paging show their defaults.",
      "Forms and the playground illustrate the product locally — nothing is routed, billed, audited or persisted.",
    ];
  }
  if (variant === "hosted-viewer") {
    return [
      "Hosted demonstration of the gateway console on a sample tenant.",
      "Usage, routing decisions and reliability views reflect demonstration traffic through approved mock models — not live customer production.",
      "Your session is read-only: administrative changes and credential management are disabled.",
      "The playground sends requests through the gateway to approved mock models only.",
    ];
  }
  return [
    "Sample tenant used to demonstrate routing, budgets, reliability and evaluation workflows.",
    "Metrics and history come from seeded demonstration traffic through mock providers.",
    "Evaluation and benchmark artefacts linked here are genuine engineering records from the repository, not numbers invented for the UI.",
  ];
}

export function DemoWorkspaceIndicator({
  variant,
  snapshotDate,
}: {
  variant: DemoWorkspaceVariant;
  snapshotDate?: string;
}) {
  const lines = disclosure(variant, snapshotDate);
  return (
    <span className="nx-demo-info inline-flex items-center gap-1.5">
      <State tone="synthetic">Demo workspace</State>
      <button
        type="button"
        className="inline-flex h-6 w-6 items-center justify-center rounded-full text-graphite hover:bg-raised hover:text-ink"
        aria-label="About this demonstration environment"
        aria-describedby="nx-demo-info-text"
      >
        <Icon name="info" size={13} />
      </button>
      <span id="nx-demo-info-text" role="tooltip" className="text-left font-normal">
        <span className="mb-1.5 block text-[0.7rem] font-semibold tracking-wide text-paper/90 uppercase">
          Demonstration environment
        </span>
        <ul className="list-disc space-y-1 pl-3.5">
          {lines.map((line) => (
            <li key={line}>{line}</li>
          ))}
        </ul>
      </span>
    </span>
  );
}