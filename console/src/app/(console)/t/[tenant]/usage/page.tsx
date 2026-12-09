import type { Metadata } from "next";
import Link from "next/link";
import { Bars } from "@/components/bars";
import { Mono, Panel, PageHeader, Problem } from "@/components/ui";
import { tryAdmin } from "@/lib/admin";
import { daysBack, parseRange, RANGES } from "@/lib/dates";
import { count, percent, usd } from "@/lib/format";
import type { Usage } from "@/lib/types";

export const metadata: Metadata = { title: "Usage and cost" };

const GROUPS = { model: "Model", project: "Project", key: "API key", day: "Day" } as const;
type Group = keyof typeof GROUPS;

export default async function UsagePage({
  params,
  searchParams,
}: {
  params: Promise<{ tenant: string }>;
  searchParams: Promise<{ days?: string; group?: string }>;
}) {
  const { tenant } = await params;
  const q = await searchParams;
  const days = parseRange(q.days, 30);
  const group: Group = q.group && q.group in GROUPS ? (q.group as Group) : "model";
  const range = daysBack(days);
  const base = `/admin/v1/tenants/${tenant}/usage?since=${range.since}&until=${range.until}`;
  const [grouped, daily] = await Promise.all([
    tryAdmin<Usage>(`${base}&group=${group}`),
    tryAdmin<Usage>(`${base}&group=day`),
  ]);
  const link = (d: number, g: Group) => `/t/${tenant}/usage?days=${d}&group=${g}`;
  return (
    <>
      <PageHeader
        title="Usage and cost"
        description="Billed requests from the usage ledger. Cost is what the gateway metered at the deployment's price; estimated rows had no provider usage report."
      />
      <nav aria-label="Range and grouping" className="mb-4 flex flex-wrap items-center gap-4 text-sm">
        <span className="flex items-center gap-1">
          <span className="text-graphite">Range</span>
          {RANGES.map((d) => (
            <Link key={d} href={link(d, group)} aria-current={d === days ? "page" : undefined}
              className={`rounded-md px-2 py-0.5 ${d === days ? "bg-signal-wash font-semibold text-signal" : "hover:bg-signal-wash"}`}>
              {d} days
            </Link>
          ))}
        </span>
        <span className="flex items-center gap-1">
          <span className="text-graphite">Group by</span>
          {(Object.keys(GROUPS) as Group[]).map((g) => (
            <Link key={g} href={link(days, g)} aria-current={g === group ? "page" : undefined}
              className={`rounded-md px-2 py-0.5 ${g === group ? "bg-signal-wash font-semibold text-signal" : "hover:bg-signal-wash"}`}>
              {GROUPS[g]}
            </Link>
          ))}
        </span>
      </nav>
      <Panel title="Daily cost" aside={`${range.since} to ${range.last}, UTC`} className="mb-4">
        {daily.ok ? (
          <Bars
            title="Daily cost in US dollars"
            data={range.all.map((day) => {
              const row = daily.data.rows.find((r) => r.key === day);
              const value = row ? Number(row.cost_usd) : 0;
              return { label: day.slice(5), value, display: usd(value) };
            })}
          />
        ) : (
          <Problem error={daily.error} what="daily usage" />
        )}
      </Panel>
      <Panel title={`By ${GROUPS[group].toLowerCase()}`}>
        {!grouped.ok ? (
          <Problem error={grouped.error} what="usage" />
        ) : grouped.data.rows.length === 0 ? (
          <p className="text-sm text-graphite">No billed requests in this range.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="tabular w-full min-w-[640px] text-sm">
              <thead className="text-left text-xs text-graphite">
                <tr>
                  <th className="py-1 font-medium">{GROUPS[group]}</th>
                  <th className="py-1 text-right font-medium">Requests</th>
                  <th className="py-1 text-right font-medium">Not ok</th>
                  <th className="py-1 text-right font-medium">Input tokens</th>
                  <th className="py-1 text-right font-medium">Output tokens</th>
                  <th className="py-1 text-right font-medium">Cost</th>
                  <th className="py-1 text-right font-medium">Estimated</th>
                </tr>
              </thead>
              <tbody>
                {[...grouped.data.rows].sort((a, b) => Number(b.cost_usd) - Number(a.cost_usd)).map((r) => (
                  <tr key={r.key ?? "none"} className="border-t border-rule">
                    <td className="py-1.5"><Mono>{r.key ?? "(none)"}</Mono></td>
                    <td className="py-1.5 text-right">{count(r.requests)}</td>
                    <td className="py-1.5 text-right">{count(r.errors)} <span className="text-2xs text-graphite">({percent(r.errors, r.requests)})</span></td>
                    <td className="py-1.5 text-right">{count(r.input_tokens)}</td>
                    <td className="py-1.5 text-right">{count(r.output_tokens)}</td>
                    <td className="py-1.5 text-right">{usd(r.cost_usd, 6)}</td>
                    <td className="py-1.5 text-right">{count(r.estimated)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>
    </>
  );
}
