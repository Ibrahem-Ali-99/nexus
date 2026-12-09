import type { Metadata } from "next";
import { ColumnChart, LineChart } from "@/components/charts";
import { Sparkline } from "@/components/sparkline";
import { ActionLink, Kpi, Meter, Panel, PageHeader, Problem, Segmented, State, type Tone } from "@/components/ui";
import { tryAdmin } from "@/lib/admin";
import { daysBack, parseRange, RANGES } from "@/lib/dates";
import { count, exclusionLabel, MISSING, percent, usd } from "@/lib/format";
import type { Budget, Decision, Usage, UsageRow } from "@/lib/types";

export const metadata: Metadata = { title: "Overview" };

const SERIES = ["var(--s1)", "var(--s2)", "var(--s3)", "var(--s4)", "var(--s5)", "var(--s6)", "var(--s7)", "var(--s8)"];

function ms(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return MISSING;
  return v >= 1000 ? `${(v / 1000).toFixed(2)} s` : `${Math.round(v)} ms`;
}

function sum(rows: UsageRow[], pick: (r: UsageRow) => number): number {
  return rows.reduce((s, r) => s + pick(r), 0);
}

/** Change of a rate (0-1) in percentage points against the previous period. */
function pointDelta(now: number | null, before: number | null, days: number): { text: string; tone: Tone; label: string } | null {
  if (now === null || before === null) return null;
  const pp = (now - before) * 100;
  if (Math.abs(pp) < 0.05) return { text: "±0 pp", tone: "neutral", label: `unchanged against the previous ${days} days` };
  return { text: `${pp > 0 ? "▲" : "▼"} ${Math.abs(pp).toFixed(1)} pp`, tone: pp > 0 ? "pass" : "hold", label: `${pp > 0 ? "up" : "down"} against the previous ${days} days` };
}

/** Change against the previous period of the same length, or nothing when there is no base. */
function delta(now: number, before: number, goodWhenUp: boolean, days: number): { text: string; tone: Tone; label: string } | null {
  if (!(before > 0)) return null;
  const change = (now - before) / before;
  if (Math.abs(change) < 0.005) return { text: "±0%", tone: "neutral", label: `unchanged against the previous ${days} days` };
  const up = change > 0;
  return {
    text: `${up ? "▲" : "▼"} ${Math.abs(change * 100).toFixed(1)}%`,
    tone: up === goodWhenUp ? "pass" : "hold",
    label: `${up ? "up" : "down"} against the previous ${days} days`,
  };
}

export default async function Overview({
  params,
  searchParams,
}: {
  params: Promise<{ tenant: string }>;
  searchParams: Promise<{ range?: string }>;
}) {
  const { tenant } = await params;
  const days = parseRange((await searchParams).range, 14);
  const range = daysBack(days);
  const prev = daysBack(days, new Date(Date.parse(`${range.since}T12:00:00Z`) - 86_400_000));
  const base = `/admin/v1/tenants/${tenant}`;
  const [byDay, before, byModel, budget, decisions] = await Promise.all([
    tryAdmin<Usage>(`${base}/usage?since=${range.since}&until=${range.until}&group=day`),
    tryAdmin<Usage>(`${base}/usage?since=${prev.since}&until=${range.since}&group=day`),
    tryAdmin<Usage>(`${base}/usage?since=${range.since}&until=${range.until}&group=model`),
    tryAdmin<Budget>(`${base}/budget`),
    tryAdmin<{ decisions: Decision[] }>(`${base}/decisions?limit=200`),
  ]);

  return (
    <>
      <PageHeader
        title="Overview"
        description="Traffic, spend, latency and routing for this tenant, from its usage ledger and decision records."
        meta={<span className="tabular">{range.since} to {range.last}, UTC days</span>}
        actions={
          <Segmented
            label="Date range"
            options={RANGES.map((r) => ({ href: `/t/${tenant}?range=${r}`, text: `${r}d`, active: r === days }))}
          />
        }
      />
      {byDay.ok ? (
        <Dashboard
          usage={byDay.data}
          previous={before.ok ? before.data : null}
          days={range.all}
          budget={budget.ok ? budget.data : null}
          span={days}
        />
      ) : (
        <Problem error={byDay.error} what="usage" />
      )}
      <div className="mt-4 grid gap-4 xl:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
        <Panel title="Model performance" description="Per model over the selected range; latency of successful requests.">
          {byModel.ok ? <ModelTable usage={byModel.data} /> : <Problem error={byModel.error} what="usage by model" />}
        </Panel>
        <Panel title="Routing intelligence" description="The latest 200 routing decisions.">
          {decisions.ok ? <Routing decisions={decisions.data.decisions} tenant={tenant} /> : <Problem error={decisions.error} what="decisions" />}
        </Panel>
      </div>
    </>
  );
}

function Dashboard({ usage, previous, days, budget, span }: { usage: Usage; previous: Usage | null; days: string[]; budget: Budget | null; span: number }) {
  const map = new Map(usage.rows.map((r) => [r.key, r]));
  const daily = days.map((d) => map.get(d) ?? null);
  const rows = usage.rows;
  const requests = sum(rows, (r) => r.requests);
  const errors = sum(rows, (r) => r.errors);
  const cost = sum(rows, (r) => Number(r.cost_usd));
  const prevRows = previous?.rows ?? [];
  const prevRequests = sum(prevRows, (r) => r.requests);
  const prevErrors = sum(prevRows, (r) => r.errors);
  const prevCost = sum(prevRows, (r) => Number(r.cost_usd));
  const lastWithLatency = [...daily].reverse().find((r) => r?.latency_p95_ms != null) ?? null;
  const successRate = requests ? (requests - errors) / requests : null;
  const prevSuccess = prevRequests ? (prevRequests - prevErrors) / prevRequests : null;
  const spent = budget ? Number(budget.spent_usd) + Number(budget.reserved_usd) : 0;
  const limit = budget ? Number(budget.limit_usd) : 0;
  const used = limit > 0 ? spent / limit : 0;
  return (
    <>
      <dl className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-5">
        <Kpi label="Requests" value={count(requests)} delta={delta(requests, prevRequests, true, span)} note={`${count(requests / days.length)} a day on average`}>
          <Sparkline values={daily.map((r) => r?.requests ?? 0)} />
        </Kpi>
        <Kpi
          label="Success rate"
          hint="Requests that ended ok, out of all requests (refusals and upstream errors count as not ok)."
          value={successRate === null ? MISSING : `${(successRate * 100).toFixed(1)}%`}
          delta={pointDelta(successRate, prevSuccess, span)}
          note={`${count(errors)} not ok`}
        >
          <Sparkline values={daily.map((r) => (r && r.requests ? (r.requests - r.errors) / r.requests : null))} color="var(--pass)" />
        </Kpi>
        <Kpi
          label="p95 latency"
          hint="95th percentile end-to-end latency of successful requests on the latest day with traffic."
          value={ms(lastWithLatency?.latency_p95_ms)}
          note={lastWithLatency ? `p50 ${ms(lastWithLatency.latency_p50_ms)} on ${lastWithLatency.key}` : "no successful requests"}
        >
          <Sparkline values={daily.map((r) => r?.latency_p95_ms ?? null)} color="var(--s2)" />
        </Kpi>
        <Kpi label="Billed cost" value={usd(cost)} delta={delta(cost, prevCost, false, span)} note={`${usd(requests ? (cost / requests) * 1000 : null)} per 1,000 requests`}>
          <Sparkline values={daily.map((r) => (r ? Number(r.cost_usd) : 0))} color="var(--s3)" />
        </Kpi>
        <Kpi
          className="col-span-2 md:col-span-1"
          label="Budget used"
          hint="Spent plus reserved this month (UTC), against the tenant budget."
          value={budget && limit > 0 ? `${(used * 100).toFixed(1)}%` : MISSING}
          note={budget ? `${usd(spent)} of ${usd(limit)}, ${budget.mode} limit` : "no tenant budget"}
        >
          {budget && limit > 0 ? <Meter value={spent} max={limit} tone={used >= 1 ? "stop" : used >= Number(budget.soft_alert_ratio) ? "hold" : "signal"} label="Tenant budget used this month" /> : null}
        </Kpi>
      </dl>
      <div className="mt-4 grid gap-4 xl:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
        <Panel title="Request activity" description="Requests per UTC day, split by outcome." aside={<ChartTable label="Request activity table" head={["Day", "Ok", "Not ok"]} rows={days.map((d, i) => [d, count((daily[i]?.requests ?? 0) - (daily[i]?.errors ?? 0)), count(daily[i]?.errors ?? 0)])} />}>
          <ColumnChart
            title="Requests per day by outcome"
            labels={days}
            unit="count"
            series={[
              { key: "ok", label: "Ok", color: "var(--s1)", values: daily.map((r) => (r ? r.requests - r.errors : 0)) },
              { key: "err", label: "Not ok", color: "var(--s2)", values: daily.map((r) => r?.errors ?? 0) },
            ]}
          />
        </Panel>
        <Panel title="Spend" description="Billed cost per UTC day." aside={<ChartTable label="Spend table" head={["Day", "Cost"]} rows={days.map((d, i) => [d, usd(daily[i]?.cost_usd ?? 0)])} />}>
          <ColumnChart title="Billed cost per day" labels={days} unit="usd" series={[{ key: "cost", label: "Cost", color: "var(--s3)", values: daily.map((r) => (r ? Number(r.cost_usd) : 0)) }]} />
        </Panel>
      </div>
      <div className="mt-4">
        <Panel title="Latency" description="End-to-end latency percentiles of successful requests, per UTC day. Gaps are days without traffic." aside={<ChartTable label="Latency table" head={["Day", "p50", "p95"]} rows={days.map((d, i) => [d, ms(daily[i]?.latency_p50_ms), ms(daily[i]?.latency_p95_ms)])} />}>
          <LineChart
            title="Latency percentiles per day"
            labels={days}
            unit="ms"
            height={180}
            series={[
              { key: "p50", label: "p50", color: "var(--s1)", values: daily.map((r) => r?.latency_p50_ms ?? null) },
              { key: "p95", label: "p95", color: "var(--s2)", values: daily.map((r) => r?.latency_p95_ms ?? null) },
            ]}
          />
        </Panel>
      </div>
    </>
  );
}

/** The chart's numbers as a table, behind a disclosure (the accessible and exact view). */
function ChartTable({ label, head, rows }: { label: string; head: string[]; rows: string[][] }) {
  return (
    <details className="group relative">
      <summary className="cursor-pointer list-none rounded px-1.5 py-0.5 text-2xs text-graphite hover:bg-raised hover:text-ink">
        Table
      </summary>
      <div className="absolute right-0 z-30 mt-1 max-h-72 w-72 overflow-auto rounded-md border border-rule bg-sheet p-2 shadow-pop">
        <table className="tabular w-full text-2xs" aria-label={label}>
          <thead>
            <tr>{head.map((h, i) => <th key={h} className={`py-1 ${i ? "text-right" : "text-left"}`}>{h}</th>)}</tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r[0]} className="border-t border-rule">
                {r.map((c, i) => <td key={i} className={`py-1 ${i ? "text-right" : ""}`}>{c}</td>)}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </details>
  );
}

function ModelTable({ usage }: { usage: Usage }) {
  const rows = [...usage.rows].sort((a, b) => b.requests - a.requests);
  if (!rows.length) return <p className="text-sm text-graphite">No requests in this range.</p>;
  const total = rows.reduce((s, r) => s + r.requests, 0);
  return (
    <div className="-mx-4 -mb-4 overflow-x-auto">
      <table className="tabular w-full min-w-[620px] text-sm">
        <thead>
          <tr className="border-b border-rule text-left">
            <th className="px-4 py-2">Model</th>
            <th className="py-2">Share of requests</th>
            <th className="py-2 text-right">Requests</th>
            <th className="py-2 text-right">Not ok</th>
            <th className="py-2 text-right">p50</th>
            <th className="py-2 text-right">p95</th>
            <th className="px-4 py-2 text-right">Cost</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => {
            const rate = r.requests ? r.errors / r.requests : 0;
            return (
              <tr key={r.key ?? "none"} className="border-t border-rule first:border-t-0">
                <td className="px-4 py-2">
                  <span className="flex items-center gap-2">
                    <span aria-hidden="true" className="h-2 w-2 shrink-0 rounded-[2px]" style={{ background: SERIES[i % SERIES.length] }} />
                    <span className="font-mono text-2xs">{r.key ?? "(none)"}</span>
                  </span>
                </td>
                <td className="w-[22%] py-2 pr-4">
                  <span className="flex items-center gap-2">
                    <span className="h-1.5 flex-1 overflow-hidden rounded-full bg-rule">
                      <span className="block h-full rounded-full" style={{ width: `${(r.requests / total) * 100}%`, background: SERIES[i % SERIES.length] }} />
                    </span>
                    <span className="w-11 text-right text-2xs text-graphite">{percent(r.requests, total)}</span>
                  </span>
                </td>
                <td className="py-2 text-right">{count(r.requests)}</td>
                <td className="py-2 text-right">{r.errors ? <State tone={rate > 0.1 ? "stop" : "hold"}>{percent(r.errors, r.requests)}</State> : <span className="text-graphite">0</span>}</td>
                <td className="py-2 text-right">{ms(r.latency_p50_ms)}</td>
                <td className="py-2 text-right">{ms(r.latency_p95_ms)}</td>
                <td className="px-4 py-2 text-right">{r.errors === r.requests && !Number(r.cost_usd) ? <span title="Every request failed: nothing was billed">—</span> : usd(r.cost_usd)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function Routing({ decisions, tenant }: { decisions: Decision[]; tenant: string }) {
  if (!decisions.length) return <p className="text-sm text-graphite">No decisions recorded yet.</p>;
  const reasons = new Map<string, number>();
  const exclusions = new Map<string, number>();
  let fallbacks = 0;
  let excludedSomething = 0;
  for (const d of decisions) {
    reasons.set(d.reason_code, (reasons.get(d.reason_code) ?? 0) + 1);
    if (d.attempts.length > 1) fallbacks += 1;
    const out = d.candidates.filter((c) => c.status !== "eligible");
    if (out.length) excludedSomething += 1;
    for (const c of out) exclusions.set(c.status, (exclusions.get(c.status) ?? 0) + 1);
  }
  const n = decisions.length;
  const topReasons = [...reasons].sort((a, b) => b[1] - a[1]).slice(0, 6);
  const topExclusions = [...exclusions].sort((a, b) => b[1] - a[1]).slice(0, 4);
  return (
    <div className="space-y-5">
      <dl className="grid grid-cols-3 gap-3">
        {[
          ["Decisions", count(n)],
          ["Needed a fallback", percent(fallbacks, n)],
          ["Had an exclusion", percent(excludedSomething, n)],
        ].map(([label, value]) => (
          <div key={label} className="rounded-md bg-raised px-3 py-2.5 ring-1 ring-rule">
            <dt className="text-2xs text-graphite">{label}</dt>
            <dd className="tabular mt-0.5 text-lg font-semibold">{value}</dd>
          </div>
        ))}
      </dl>
      <div>
        <h3 className="mb-2 text-2xs font-medium text-graphite">Why the model was chosen</h3>
        <ul className="space-y-1.5">
          {topReasons.map(([reason, k]) => (
            <li key={reason} className="grid grid-cols-[minmax(0,1fr)_40%_3rem] items-center gap-3 text-sm">
              <span className="truncate font-mono text-2xs" title={reason}>{reason}</span>
              <span className="h-1.5 overflow-hidden rounded-full bg-rule">
                <span className="block h-full rounded-full bg-signal" style={{ width: `${(k / n) * 100}%` }} />
              </span>
              <span className="tabular text-right text-2xs text-graphite">{count(k)}</span>
            </li>
          ))}
        </ul>
      </div>
      {topExclusions.length ? (
        <div>
          <h3 className="mb-2 text-2xs font-medium text-graphite">Constraints that removed candidates</h3>
          <ul className="flex flex-wrap gap-1.5">
            {topExclusions.map(([code, k]) => (
              <li key={code}>
                <State tone="hold">
                  {exclusionLabel(code)} <span className="tabular">{count(k)}</span>
                </State>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      <ActionLink href={`/t/${tenant}/decisions`}>Explore decisions</ActionLink>
    </div>
  );
}
