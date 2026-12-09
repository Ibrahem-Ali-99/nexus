import { EXCLUSIONS } from "@/lib/format";
import type { Attempt, Candidate } from "@/lib/types";

/** The constraint funnel (docs/FRONTEND_SPEC.md §5): each candidate is a track through the
 * filter's checks in the order the gateway applies them. A track stops at the check that
 * removed it (a red signal); eligible tracks reach ranking, and the chosen one is drawn in the
 * accent. Rendered as a table, so it reads the same with a screen reader. */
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
  const removed = (code: string) => candidates.filter((c) => c.status === code).length;
  return (
    <div className="-mx-4 -mb-4 overflow-x-auto">
      <table className="w-full min-w-[680px] border-separate border-spacing-0 text-sm">
        <caption className="sr-only">
          Candidates and the constraint that excluded each one, in the order the gateway checks them
        </caption>
        <thead>
          <tr className="text-left">
            <th scope="col" className="border-b border-rule px-4 py-2">Candidate</th>
            {stages.map((s) => (
              <th key={s.code} scope="col" className="border-b border-rule px-1 py-2 text-center">
                <span className="block">{s.label}</span>
                <span className={`tabular block text-[11px] font-normal ${removed(s.code) ? "text-stop" : "text-faint"}`}>
                  {removed(s.code) ? `${removed(s.code)} out` : "pass"}
                </span>
              </th>
            ))}
            <th scope="col" className="border-b border-rule px-4 py-2">Result</th>
          </tr>
        </thead>
        <tbody>
          {candidates.map((c) => {
            // A status the console does not know still stops the track (at the last column).
            const known = stages.findIndex((s) => s.code === c.status);
            const stop = c.status === "eligible" ? -1 : known === -1 ? stages.length - 1 : known;
            const isChosen = c.model === chosen;
            const stroke = isChosen ? "var(--signal)" : c.status === "eligible" ? "var(--graphite)" : "var(--faint)";
            const weight = isChosen ? 3 : 2;
            return (
              <tr key={c.model} className={isChosen ? "bg-signal-wash/60" : ""}>
                <th scope="row" className="px-4 py-2.5 text-left font-mono text-2xs font-normal">
                  {c.model}
                </th>
                {stages.map((s, i) => {
                  const passed = stop === -1 || i < stop;
                  const here = i === stop;
                  return (
                    <td key={s.code} className="relative h-10 px-0 text-center">
                      <span className="sr-only">{here ? `excluded by ${s.label}` : passed ? `passed ${s.label}` : "not reached"}</span>
                      {passed || here ? (
                        <span
                          aria-hidden="true"
                          className="absolute top-1/2 left-0 h-0 -translate-y-1/2"
                          style={{ borderTop: `${weight}px solid ${stroke}`, width: here ? "50%" : "100%" }}
                        />
                      ) : (
                        <span aria-hidden="true" className="absolute top-1/2 left-0 h-0 w-full border-t border-dashed border-rule" />
                      )}
                      {passed ? (
                        <span
                          aria-hidden="true"
                          className="relative z-10 inline-block h-2 w-2 rounded-full border-2 bg-sheet"
                          style={{ borderColor: stroke }}
                        />
                      ) : null}
                      {here ? (
                        <span aria-hidden="true" className="relative z-10 inline-block h-3.5 w-3.5 rotate-45 rounded-[2px] border-2 border-stop bg-stop-wash" />
                      ) : null}
                    </td>
                  );
                })}
                <td className="px-4 py-2.5 whitespace-nowrap">
                  {c.status === "eligible" ? (
                    <span className={isChosen ? "font-semibold text-signal" : "text-ink"}>
                      {isChosen ? "◆ Chosen" : `Eligible${c.rank ? `, rank ${c.rank}` : ""}`}
                      {outcome.has(c.model) ? <span className="ml-1.5 text-2xs font-normal text-graphite">attempt {outcome.get(c.model)}</span> : null}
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
