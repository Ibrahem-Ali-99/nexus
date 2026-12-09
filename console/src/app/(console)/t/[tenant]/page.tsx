import type { Metadata } from "next";
import Link from "next/link";
import { Bars } from "@/components/bars";
import { Panel, PageHeader, Problem, Stat, State } from "@/components/ui";
import { tryAdmin } from "@/lib/admin";
import { daysBack } from "@/lib/dates";
import { compact, count, percent, usd } from "@/lib/format";
import type { Budget, Decision, Usage } from "@/lib/types";

export const metadata: Metadata = { title: "Overview" };

export default async function Overview({ params }: { params: Promise<{ tenant: string }> }) {
  const { tenant } = await params;
  const range = daysBack(14);
  const base = `/admin/v1/tenants/${tenant}`;
  const [byDay, byModel, budget, decisions] = await Promise.all([
    tryAdmin<Usage>(`${base}/usage?since=${range.since}&until=${range.until}&group=day`),
    tryAdmin<Usage>(`${base}/usage?since=${range.since}&until=${range.until}&group=model`),
    tryAdmin<Budget>(`${base}/budget`),
    tryAdmin<{ decisions: Decision[] }>(`${base}/decisions?limit=200`),
  ]);

  return (
    <>
      <PageHeader
        title="Overview"
        description="The last 14 days of traffic for this tenant, from its usage ledger and decision records."
      />
      {byDay.ok ? <Totals usage={byDay.data} days={range.all} budget={budget.ok ? budget.data : null} /> : <Problem error={byDay.error} what="usage" />}
      <div className="mt-4 grid gap-4 xl:grid-cols-2">
        <Panel title="Requests by model" aside={`${range.since} to ${range.last}`}>
          {byModel.ok ? <ModelTable usage={byModel.data} /> : <Problem error={byModel.error} what="usage by model" />}
        </Panel>
        <Panel title="How requests were routed" aside="latest 200 decisions">
          {decisions.ok ? <Routing decisions={decisions.data.decisions} tenant={tenant} /> : <Problem error={decisions.error} what="decisions" />}
        </Panel>
      </div>
    </>
  );
}

function Totals({ usage, days, budget }: { usage: Usage; days: string[]; budget: Budget | null }) {
  const byDay = new Map(usage.rows.map((r) => [r.key, r]));
  const requests = usage.rows.reduce((s, r) => s + r.requests, 0);
  const errors = usage.rows.reduce((s, r) => s + r.errors, 0);
  const cost = usage.rows.reduce((s, r) => s + Number(r.cost_usd), 0);
  const tokens = usage.rows.reduce((s, r) => s + r.input_tokens + r.output_tokens, 0);
  const estimated = usage.rows.reduce((s, r) => s + r.estimated, 0);
  return (
    <div className="grid gap-4 lg:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
      <Panel title="Daily requests" aside="UTC days">
        <Bars
          title="Daily requests"
          data={days.map((day) => {
            const value = byDay.get(day)?.requests ?? 0;
            return { label: day.slice(5), value, display: `${count(value)} requests` };
          })}
        />
      </Panel>
      <Panel title="Totals">
        <dl className="grid grid-cols-2 gap-4">
          <Stat label="Requests" value={count(requests)} />
          <Stat label="Error rate" value={percent(errors, requests)} note={`${count(errors)} not ok`} />
          <Stat label="Billed cost" value={usd(cost)} note={estimated ? `${count(estimated)} estimated` : undefined} />
          <Stat label="Tokens" value={compact(tokens)} />
          <Stat
            label="Budget headroom"
            value={budget ? usd(budget.headroom_usd) : "—"}
            note={budget ? `of ${usd(budget.limit_usd)} this month (UTC), ${budget.mode}` : "no tenant budget"}
          />
        </dl>
      </Panel>
    </div>
  );
}

function ModelTable({ usage }: { usage: Usage }) {
  const rows = [...usage.rows].sort((a, b) => b.requests - a.requests);
  if (!rows.length) return <p className="text-sm text-graphite">No requests in this range.</p>;
  return (
    <table className="tabular w-full text-sm">
      <thead className="text-left text-xs text-graphite">
        <tr>
          <th className="py-1 font-medium">Model</th>
          <th className="py-1 text-right font-medium">Requests</th>
          <th className="py-1 text-right font-medium">Errors</th>
          <th className="py-1 text-right font-medium">Cost</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => (
          <tr key={r.key ?? "none"} className="border-t border-rule">
            <td className="py-1.5 font-mono text-2xs">{r.key ?? "(none)"}</td>
            <td className="py-1.5 text-right">{count(r.requests)}</td>
            <td className="py-1.5 text-right">{r.errors ? <State tone="stop">{count(r.errors)}</State> : "0"}</td>
            <td className="py-1.5 text-right">{usd(r.cost_usd)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function Routing({ decisions, tenant }: { decisions: Decision[]; tenant: string }) {
  if (!decisions.length) return <p className="text-sm text-graphite">No decisions recorded yet.</p>;
  const reasons = new Map<string, number>();
  let fallbacks = 0;
  let excludedSomething = 0;
  for (const d of decisions) {
    reasons.set(d.reason_code, (reasons.get(d.reason_code) ?? 0) + 1);
    if (d.attempts.length > 1) fallbacks += 1;
    if (d.candidates.some((c) => c.status !== "eligible")) excludedSomething += 1;
  }
  return (
    <>
      <dl className="mb-4 grid grid-cols-3 gap-4">
        <Stat label="Decisions" value={count(decisions.length)} />
        <Stat label="Needed a fallback" value={count(fallbacks)} />
        <Stat label="Had a candidate excluded" value={count(excludedSomething)} />
      </dl>
      <ul className="space-y-1 text-sm">
        {[...reasons].sort((a, b) => b[1] - a[1]).map(([reason, n]) => (
          <li key={reason} className="flex justify-between border-t border-rule pt-1">
            <span className="font-mono text-2xs">{reason}</span>
            <span className="tabular">{count(n)}</span>
          </li>
        ))}
      </ul>
      <Link href={`/t/${tenant}/decisions`} className="mt-3 inline-block text-sm font-medium text-signal underline-offset-2 hover:underline">
        Open decisions
      </Link>
    </>
  );
}
