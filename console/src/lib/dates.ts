/** UTC calendar days, as the usage API counts them (inclusive range). */
export function isoDay(d: Date): string {
  return d.toISOString().slice(0, 10);
}

/** The last `days` UTC days including today. `until` is exclusive, as the usage API expects,
 * so it is tomorrow; `last` is the final day shown. */
export function daysBack(
  days: number,
  now = new Date(),
): { since: string; until: string; last: string; all: string[] } {
  const all: string[] = [];
  for (let i = days - 1; i >= 0; i -= 1) {
    all.push(isoDay(new Date(now.getTime() - i * 86_400_000)));
  }
  return { since: all[0]!, until: isoDay(new Date(now.getTime() + 86_400_000)), last: all.at(-1)!, all };
}

export const RANGES = [7, 14, 30, 90] as const;
export function parseRange(value: string | undefined, fallback = 14): number {
  const n = Number(value);
  return (RANGES as readonly number[]).includes(n) ? n : fallback;
}
