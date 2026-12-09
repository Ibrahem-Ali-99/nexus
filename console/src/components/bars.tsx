import { MISSING } from "@/lib/format";

export type Bar = { label: string; value: number; display: string };

/** A single-series column chart (one hue, so identity needs no legend). Each column carries a
 * hover title and the same numbers are always available as a table beside it. */
export function Bars({ data, title, height = 140 }: { data: Bar[]; title: string; height?: number }) {
  if (!data.length) return <p className="text-sm text-graphite">No data in this range.</p>;
  const max = Math.max(...data.map((d) => d.value), 0);
  const width = 100 / data.length;
  return (
    <figure>
      <svg
        role="img"
        aria-label={`${title}: ${data.map((d) => `${d.label} ${d.display}`).join(", ")}`}
        viewBox={`0 0 100 ${height}`}
        preserveAspectRatio="none"
        className="block h-[140px] w-full"
      >
        <line x1="0" x2="100" y1={height - 0.5} y2={height - 0.5} stroke="var(--rule)" vectorEffect="non-scaling-stroke" />
        {data.map((d, i) => {
          const h = max > 0 ? Math.max((d.value / max) * (height - 8), d.value > 0 ? 2 : 0) : 0;
          return (
            <g key={d.label}>
              <title>{`${d.label}: ${d.display}`}</title>
              <rect x={i * width} y={0} width={width} height={height} fill="transparent" />
              <rect
                x={i * width + width * 0.18}
                y={height - h}
                width={width * 0.64}
                height={h}
                rx="0.6"
                fill="var(--signal)"
              />
            </g>
          );
        })}
      </svg>
      <figcaption className="mt-1 flex justify-between text-2xs text-graphite">
        <span>{data[0]?.label ?? MISSING}</span>
        <span>max {data.find((d) => d.value === max)?.display ?? MISSING}</span>
        <span>{data.at(-1)?.label ?? MISSING}</span>
      </figcaption>
    </figure>
  );
}
