"use client";

// Static showcase: the same actions as src/lib/mutations.ts, simulated. Forms render exactly as
// in the console; submitting explains what the real platform would do and changes nothing.

export type ActionState = { ok: boolean; message: string | null };

const SIMULATED =
  "Simulated: the static showcase has no backend, so nothing was changed. In a NEXUS deployment this calls the admin API, which checks your role and writes an audit record.";

async function simulated(): Promise<ActionState> {
  return { ok: false, message: SIMULATED };
}

export const activateRoute = simulated;
export const deactivateRoute = simulated;
export const setBudget = simulated;
export const setLimits = simulated;
export const revokeKey = simulated;
export const revokeCredential = simulated;
export const setShadowState = simulated;
export const purgeCache = simulated;
