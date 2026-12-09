"use client";

import { useEffect, useRef, useState } from "react";

/** Interactive charts drawn in SVG at the container's pixel width (no chart dependency).
 * Conventions (docs/DESIGN_SYSTEM.md, dataviz method): one y-axis, recessive grid, thin marks
 * with rounded data ends, a 2 px gap between stacked fills, a legend for two or more series,
 * a hover/focus tooltip on every mark, and the caller supplies a table view of the same data. */

export type Series = { key: string; label: string; color: string; values: (number | null)[] };

type Common = {
  title: string;
  labels: string[];
  series: Series[];
  unit: Unit;
  height?: number;
  /** Shorter label for the x axis ticks (defaults to the label). */
  tick?: (label: string) => string; // client-side only
};

function isoDay(l: string): string {
  return /^\d{4}-\d{2}-\d{2}$/.test(l) ? l.slice(5) : l;
}

export type Unit = "count" | "usd" | "ms";

function formatter(unit: Unit): (n: number) => string {
  if (unit === "usd") return (n) => (n === 0 ? "$0" : n < 0.01 ? `$${n.toFixed(4)}` : `$${n.toFixed(2)}`);
  if (unit === "ms") return (n) => (n >= 1000 ? `${(n / 1000).toFixed(1)} s` : `${Math.round(n)} ms`);
  return (n) =>
    new Intl.NumberFormat("en-US", { notation: n >= 10000 ? "compact" : "standard", maximumFractionDigits: 1 }).format(n);
}

const PAD = { top: 10, right: 8, bottom: 22 };

function gutter(ticks: number[], format: (n: number) => string): number {
  return 12 + Math.max(...ticks.map((t) => format(t).length)) * 6.4;
}

function useWidth<T extends HTMLElement>(): [React.RefObject<T | null>, number] {
  const ref = useRef<T>(null);
  const [width, setWidth] = useState(0);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const ro = new ResizeObserver(([entry]) => setWidth(Math.floor(entry!.contentRect.width)));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, width];
}

/** "Nice" round axis maximum and ticks. */
function scale(max: number): number[] {
  if (!(max > 0)) return [0, 1];
  const raw = max / 4;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw) ?? raw;
  const ticks: number[] = [];
  for (let v = 0; v <= max + step * 0.999; v += step) ticks.push(Number(v.toPrecision(12)));
  return ticks.length > 1 ? ticks : [0, step];
}

function Legend({ series }: { series: Series[] }) {
  if (series.length < 2) return null;
  return (
    <ul className="mb-2 flex flex-wrap gap-x-4 gap-y-1 text-2xs text-graphite">
      {series.map((s) => (
        <li key={s.key} className="flex items-center gap-1.5">
          <span aria-hidden="true" className="h-2 w-2 rounded-[2px]" style={{ background: s.color }} />
          {s.label}
        </li>
      ))}
    </ul>
  );
}

function Tooltip({ x, width, label, rows }: { x: number; width: number; label: string; rows: { label: string; color: string; value: string }[] }) {
  const left = Math.min(Math.max(x - 80, 0), Math.max(width - 168, 0));
  return (
    <div
      aria-hidden="true"
      className="pointer-events-none absolute top-0 z-20 w-[168px] rounded-md border border-rule bg-sheet px-2.5 py-2 text-2xs shadow-pop"
      style={{ left }}
    >
      <p className="mb-1 font-medium text-ink">{label}</p>
      {rows.map((r) => (
        <p key={r.label} className="flex items-center justify-between gap-3 text-graphite">
          <span className="flex items-center gap-1.5">
            <span className="h-2 w-2 rounded-[2px]" style={{ background: r.color }} />
            {r.label}
          </span>
          <span className="tabular font-medium text-ink">{r.value}</span>
        </p>
      ))}
    </div>
  );
}

function Frame({
  left,
  width,
  height,
  ticks,
  y,
  format,
  labels,
  x,
  tick,
}: {
  left: number;
  width: number;
  height: number;
  ticks: number[];
  y: (v: number) => number;
  format: (n: number) => string;
  labels: string[];
  x: (i: number) => number;
  tick: (label: string) => string;
}) {
  // At most ~7 x labels, always including the last.
  const every = Math.max(1, Math.ceil(labels.length / Math.max(2, Math.floor((width - left) / 70))));
  return (
    <g>
      {ticks.map((t) => (
        <g key={t}>
          <line x1={left} x2={width - PAD.right} y1={y(t)} y2={y(t)} stroke="var(--rule)" strokeDasharray={t === 0 ? undefined : "2 3"} />
          <text x={left - 6} y={y(t)} dy="0.32em" textAnchor="end" fontSize="11" fill="var(--faint)" className="tabular">
            {format(t)}
          </text>
        </g>
      ))}
      {labels.map((l, i) =>
        i === labels.length - 1 || (i % every === 0 && labels.length - 1 - i >= every * 0.6) ? (
          <text key={l} x={x(i)} y={height - 6} textAnchor="middle" fontSize="11" fill="var(--faint)">
            {tick(l)}
          </text>
        ) : null,
      )}
    </g>
  );
}

/** Columns per label; several series stack. Null values are gaps ("no data"), not zero. */
export function ColumnChart({ title, labels, series, unit, height = 200, tick = isoDay }: Common) {
  const format = formatter(unit);
  const [ref, width] = useWidth<HTMLDivElement>();
  const [active, setActive] = useState<number | null>(null);
  const totals = labels.map((_, i) => series.reduce((s, se) => s + (se.values[i] ?? 0), 0));
  const ticks = scale(Math.max(...totals, 0));
  const top = ticks.at(-1)!;
  const left = gutter(ticks, format);
  const plotW = Math.max(width - left - PAD.right, 1);
  const band = plotW / Math.max(labels.length, 1);
  const barW = Math.max(Math.min(band * 0.62, 28), 2);
  const y = (v: number) => PAD.top + (1 - v / top) * (height - PAD.top - PAD.bottom);
  const x = (i: number) => left + band * i + band / 2;
  return (
    <figure className="min-w-0">
      <Legend series={series} />
      <div ref={ref} className="relative" onMouseLeave={() => setActive(null)}>
        {width > 0 ? (
          <svg width={width} height={height} role="group" aria-label={title} className="block overflow-visible">
            <Frame left={left} width={width} height={height} ticks={ticks} y={y} format={format} labels={labels} x={x} tick={tick} />
            {labels.map((label, i) => {
              let base = 0;
              const segs = series.map((s, si) => {
                const v = Math.max(s.values[i] ?? 0, 0);
                const y0 = y(base);
                base += v;
                const y1 = y(base);
                const isTop = series.slice(si + 1).every((later) => !(later.values[i] ?? 0));
                const h = Math.max(y0 - y1 - (si > 0 && v > 0 ? 2 : 0), v > 0 ? 1.5 : 0);
                return v > 0 ? (
                  <rect
                    key={s.key}
                    x={x(i) - barW / 2}
                    y={y1}
                    width={barW}
                    height={h}
                    rx={isTop ? Math.min(3, barW / 3) : 0}
                    fill={s.color}
                    opacity={active === null || active === i ? 1 : 0.45}
                  />
                ) : null;
              });
              return (
                <g key={label}>
                  {segs}
                  <rect
                    x={x(i) - band / 2}
                    y={PAD.top}
                    width={band}
                    height={height - PAD.top - PAD.bottom}
                    fill="transparent"
                    tabIndex={0}
                    role="img"
                    aria-label={`${label}: ${series.map((s) => `${s.label} ${s.values[i] === null ? "no data" : format(s.values[i]!)}`).join(", ")}`}
                    onMouseEnter={() => setActive(i)}
                    onFocus={() => setActive(i)}
                    onBlur={() => setActive(null)}
                    onKeyDown={(e) => {
                      if (e.key === "Escape") setActive(null);
                    }}
                    className="outline-none focus-visible:stroke-signal"
                    strokeWidth={1.5}
                  />
                </g>
              );
            })}
          </svg>
        ) : (
          <div style={{ height }} />
        )}
        {active !== null && width > 0 ? (
          <Tooltip
            x={x(active)}
            width={width}
            label={labels[active]!}
            rows={series.map((s) => ({ label: s.label, color: s.color, value: s.values[active] === null ? "—" : format(s.values[active]!) }))}
          />
        ) : null}
      </div>
    </figure>
  );
}

/** Lines over the labels with a crosshair. Null values break the line. */
export function LineChart({ title, labels, series, unit, height = 200, tick = isoDay }: Common) {
  const format = formatter(unit);
  const [ref, width] = useWidth<HTMLDivElement>();
  const [active, setActive] = useState<number | null>(null);
  const all = series.flatMap((s) => s.values.filter((v): v is number => v !== null));
  const ticks = scale(Math.max(...all, 0));
  const top = ticks.at(-1)!;
  const left = gutter(ticks, format);
  const plotW = Math.max(width - left - PAD.right, 1);
  const step = labels.length > 1 ? plotW / (labels.length - 1) : 0;
  const x = (i: number) => left + (labels.length > 1 ? step * i : plotW / 2);
  const y = (v: number) => PAD.top + (1 - v / top) * (height - PAD.top - PAD.bottom);
  const path = (values: (number | null)[]) => {
    let d = "";
    let pen = false;
    values.forEach((v, i) => {
      if (v === null) {
        pen = false;
        return;
      }
      d += `${pen ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`;
      pen = true;
    });
    return d;
  };
  const pick = (clientX: number, rect: DOMRect) => {
    const i = Math.round((clientX - rect.left - left) / (step || 1));
    setActive(Math.min(Math.max(i, 0), labels.length - 1));
  };
  return (
    <figure className="min-w-0">
      <Legend series={series} />
      <div ref={ref} className="relative" onMouseLeave={() => setActive(null)}>
        {width > 0 ? (
          <svg
            width={width}
            height={height}
            role="img"
            aria-label={`${title}, ${labels[0] ?? ""} to ${labels.at(-1) ?? ""}. Use the arrow keys to read each day; the Table view lists every value.`}
            tabIndex={0}
            onMouseMove={(e) => pick(e.clientX, e.currentTarget.getBoundingClientRect())}
            onKeyDown={(e) => {
              if (e.key === "ArrowRight") setActive((a) => Math.min((a ?? -1) + 1, labels.length - 1));
              if (e.key === "ArrowLeft") setActive((a) => Math.max((a ?? labels.length) - 1, 0));
              if (e.key === "Escape") setActive(null);
            }}
            onBlur={() => setActive(null)}
            className="block overflow-visible rounded-sm outline-none focus-visible:ring-2 focus-visible:ring-signal"
          >
            <Frame left={left} width={width} height={height} ticks={ticks} y={y} format={format} labels={labels} x={x} tick={tick} />
            {active !== null ? (
              <line x1={x(active)} x2={x(active)} y1={PAD.top} y2={height - PAD.bottom} stroke="var(--rule-strong)" />
            ) : null}
            {series.map((s) => (
              <g key={s.key}>
                <path d={path(s.values)} fill="none" stroke={s.color} strokeWidth="2" strokeLinejoin="round" strokeLinecap="round" />
                {s.values.map((v, i) =>
                  v !== null && (active === i || s.values.filter((w) => w !== null).length === 1) ? (
                    <circle key={i} cx={x(i)} cy={y(v)} r="4" fill={s.color} stroke="var(--sheet)" strokeWidth="2" />
                  ) : null,
                )}
              </g>
            ))}
          </svg>
        ) : (
          <div style={{ height }} />
        )}
        <p className="sr-only" aria-live="polite">{active === null ? "" : `${labels[active]}: ${series.map((s) => `${s.label} ${s.values[active] === null ? "no data" : format(s.values[active]!)}`).join(", ")}`}</p>
        {active !== null && width > 0 ? (
          <Tooltip
            x={x(active)}
            width={width}
            label={labels[active]!}
            rows={series.map((s) => ({ label: s.label, color: s.color, value: s.values[active] === null ? "—" : format(s.values[active]!) }))}
          />
        ) : null}
      </div>
    </figure>
  );
}
