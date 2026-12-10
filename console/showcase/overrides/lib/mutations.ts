"use client";

// Static showcase: the same actions as src/lib/mutations.ts, simulated. Forms render exactly as
// in the console; submitting explains what the real platform would do and changes nothing.

export type ActionState = { ok: boolean; message: string | null };

const SIMULATED =
  "Demo workspace preview only — configuration was not changed. In a deployed NEXUS stack this action runs through the admin API with role checks and an audit record.";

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
