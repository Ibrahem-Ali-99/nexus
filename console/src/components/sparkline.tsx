/** A tiny trend line for a KPI tile (decorative: the tile states the value, and the full chart
 * and its table carry the series). Nulls break the line. */
export function Sparkline({ values, color = "var(--signal)", height = 28 }: { values: (number | null)[]; color?: string; height?: number }) {
  const nums = values.filter((v): v is number => v !== null);
  if (nums.length < 2) return <div style={{ height }} />;
  const max = Math.max(...nums);
  const min = Math.min(...nums, 0);
  const w = 100;
  const step = w / (values.length - 1);
  let d = "";
  let pen = false;
  values.forEach((v, i) => {
    if (v === null) {
      pen = false;
      return;
    }
    const y = height - 2 - ((v - min) / (max - min || 1)) * (height - 4);
    d += `${pen ? "L" : "M"}${(i * step).toFixed(2)},${y.toFixed(2)}`;
    pen = true;
  });
  return (
    <svg viewBox={`0 0 ${w} ${height}`} preserveAspectRatio="none" aria-hidden="true" className="block w-full" style={{ height }}>
      <path d={d} fill="none" stroke={color} strokeWidth="1.5" vectorEffect="non-scaling-stroke" strokeLinejoin="round" />
    </svg>
  );
}
