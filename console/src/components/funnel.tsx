import { EXCLUSIONS } from "@/lib/format";
import type { Attempt, Candidate } from "@/lib/types";

/** The constraint funnel (docs/FRONTEND_SPEC.md §5): each candidate is a track through the
 * filter's checks in the order the gateway applies them. A track stops at the check that
 * removed it; eligible tracks reach ranking, and the chosen one is drawn in the signal colour.
 * Rendered as a table, so it reads the same with a screen reader. */
export function Funnel({
  candidates,
  chosen,
  attempts,
}: {
  candidates: Candidate[];
  chosen: string | null;
  attempts: Attempt[];
}) {
  const used = new Set(candidates.map((c) => c.status));
  // Only show checks that removed something, plus a few always-relevant ones, to stay compact.
  const stages = EXCLUSIONS.filter(
    (e) => used.has(e.code) || ["privacy_tier", "region", "capability", "context_window"].includes(e.code),
  );
  const outcome = new Map(attempts.map((a) => [a.model, a.outcome]));
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[640px] border-separate border-spacing-0 text-sm">
        <caption className="sr-only">
          Candidates and the constraint that excluded each one, in the order the gateway checks them
        </caption>
        <thead>
          <tr className="text-left text-2xs text-graphite">
            <th scope="col" className="py-1 pr-3 font-medium">Candidate</th>
            {stages.map((s) => (
              <th key={s.code} scope="col" className="px-1 py-1 text-center font-medium">
                {s.label}
              </th>
            ))}
            <th scope="col" className="py-1 pl-3 font-medium">Result</th>
          </tr>
        </thead>
        <tbody>
          {candidates.map((c) => {
            // A status the console does not know still stops the track (at the last column).
            const known = stages.findIndex((s) => s.code === c.status);
            const stop = c.status === "eligible" ? -1 : known === -1 ? stages.length - 1 : known;
            const isChosen = c.model === chosen;
            const stroke = isChosen ? "var(--signal)" : c.status === "eligible" ? "var(--graphite)" : "var(--rule)";
            return (
              <tr key={c.model}>
                <th scope="row" className="py-2 pr-3 text-left font-mono text-2xs font-normal">
                  {c.model}
                </th>
                {stages.map((s, i) => {
                  const passed = stop === -1 || i < stop;
                  const here = i === stop;
                  return (
                    <td key={s.code} className="relative h-9 px-0 text-center">
                      <span className="sr-only">{here ? `excluded by ${s.label}` : passed ? `passed ${s.label}` : "not reached"}</span>
                      {passed || here ? (
                        <span
                          aria-hidden="true"
                          className="absolute top-1/2 left-0 h-0 border-t-2"
                          style={{ borderColor: stroke, width: here ? "50%" : "100%" }}
                        />
                      ) : null}
                      {here ? (
                        <span aria-hidden="true" className="relative z-10 inline-block h-3 w-3 rotate-45 border-2 border-stop bg-sheet" />
                      ) : null}
                    </td>
                  );
                })}
                <td className="py-2 pl-3 whitespace-nowrap">
                  {c.status === "eligible" ? (
                    <span className={isChosen ? "font-semibold text-signal" : ""}>
                      {isChosen ? "◆ Chosen" : `Eligible${c.rank ? `, rank ${c.rank}` : ""}`}
                      {outcome.has(c.model) ? <span className="ml-1 text-2xs text-graphite">({outcome.get(c.model)})</span> : null}
                    </span>
                  ) : (
                    <span className="text-stop">■ {EXCLUSIONS.find((e) => e.code === c.status)?.label ?? c.status}</span>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
