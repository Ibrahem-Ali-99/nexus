"use server";

import { revalidatePath } from "next/cache";
import { admin, AdminError } from "@/lib/admin";
import type { Method } from "@/lib/paths";

export type ActionState = { ok: boolean; message: string | null };

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const ROUTE = /^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$/;
const SHADOW = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const RUN = /^[a-z0-9][a-z0-9._-]{0,199}$/;

function field(form: FormData, name: string, pattern: RegExp): string {
  const value = String(form.get(name) ?? "").trim();
  if (!pattern.test(value)) throw new AdminError(422, `${name} is not valid`);
  return value;
}

function optionalInt(form: FormData, name: string): number | null {
  const raw = String(form.get(name) ?? "").trim();
  if (raw === "") return null;
  const n = Number(raw);
  if (!Number.isInteger(n) || n < 1) throw new AdminError(422, `${name} must be a whole number above 0`);
  return n;
}

/** Runs one admin call; the admin API enforces the permission and audits the change. */
async function perform(
  method: Method,
  path: string,
  body: unknown,
  done: string,
  revalidate: string,
): Promise<ActionState> {
  try {
    await admin(method, path, body);
  } catch (error) {
    if (error instanceof AdminError) {
      const prefix = error.status === 403 ? "Your role cannot do this." : error.status === 409 ? "Refused:" : "Failed:";
      return { ok: false, message: `${prefix} ${error.detail}` };
    }
    throw error;
  }
  revalidatePath(revalidate);
  return { ok: true, message: done };
}

export async function activateRoute(_: ActionState, form: FormData): Promise<ActionState> {
  try {
    const tenant = field(form, "tenant", UUID);
    const name = field(form, "name", ROUTE);
    const version = optionalInt(form, "version");
    const run = String(form.get("run") ?? "").trim();
    if (run && !RUN.test(run)) throw new AdminError(422, "run id is not valid");
    return await perform(
      "POST",
      `/admin/v1/tenants/${tenant}/routes/${name}/activate`,
      { version, evaluation_run_id: run || null },
      `Activated version ${version}.`,
      `/t/${tenant}/routes`,
    );
  } catch (error) {
    if (error instanceof AdminError) return { ok: false, message: error.detail };
    throw error;
  }
}

export async function deactivateRoute(_: ActionState, form: FormData): Promise<ActionState> {
  try {
    const tenant = field(form, "tenant", UUID);
    const name = field(form, "name", ROUTE);
    return await perform("POST", `/admin/v1/tenants/${tenant}/routes/${name}/deactivate`, undefined, "Deactivated.", `/t/${tenant}/routes`);
  } catch (error) {
    if (error instanceof AdminError) return { ok: false, message: error.detail };
    throw error;
  }
}

export async function setBudget(_: ActionState, form: FormData): Promise<ActionState> {
  try {
    const tenant = field(form, "tenant", UUID);
    const limit = String(form.get("limit_usd") ?? "").trim();
    if (!/^\d{1,9}(\.\d{1,9})?$/.test(limit)) throw new AdminError(422, "Enter the limit in US dollars, for example 25.00");
    const mode = form.get("mode") === "soft" ? "soft" : "hard";
    return await perform("PUT", `/admin/v1/tenants/${tenant}/budget`, { limit_usd: limit, mode }, "Budget saved.", `/t/${tenant}/budgets`);
  } catch (error) {
    if (error instanceof AdminError) return { ok: false, message: error.detail };
    throw error;
  }
}

export async function setLimits(_: ActionState, form: FormData): Promise<ActionState> {
  try {
    const tenant = field(form, "tenant", UUID);
    const body = {
      requests_per_minute: optionalInt(form, "requests_per_minute"),
      tokens_per_minute: optionalInt(form, "tokens_per_minute"),
      max_concurrency: optionalInt(form, "max_concurrency"),
    };
    return await perform("PUT", `/admin/v1/tenants/${tenant}/limits`, body, "Limits saved.", `/t/${tenant}/budgets`);
  } catch (error) {
    if (error instanceof AdminError) return { ok: false, message: error.detail };
    throw error;
  }
}

export async function revokeKey(_: ActionState, form: FormData): Promise<ActionState> {
  try {
    const tenant = field(form, "tenant", UUID);
    const key = field(form, "key", UUID);
    return await perform("POST", `/admin/v1/tenants/${tenant}/keys/${key}/revoke`, undefined, "Key revoked.", `/t/${tenant}/access`);
  } catch (error) {
    if (error instanceof AdminError) return { ok: false, message: error.detail };
    throw error;
  }
}

export async function revokeCredential(_: ActionState, form: FormData): Promise<ActionState> {
  try {
    const tenant = field(form, "tenant", UUID);
    const credential = field(form, "credential", UUID);
    return await perform("POST", `/admin/v1/credentials/${credential}/revoke`, undefined, "Credential revoked.", `/t/${tenant}/access`);
  } catch (error) {
    if (error instanceof AdminError) return { ok: false, message: error.detail };
    throw error;
  }
}

export async function setShadowState(_: ActionState, form: FormData): Promise<ActionState> {
  try {
    const tenant = field(form, "tenant", UUID);
    const name = field(form, "name", SHADOW);
    const enabled = form.get("enabled") === "true";
    return await perform(
      "POST",
      `/admin/v1/tenants/${tenant}/shadow-policies/${name}/state`,
      { enabled },
      enabled ? "Shadow policy resumed." : "Shadow policy paused.",
      `/t/${tenant}/shadow`,
    );
  } catch (error) {
    if (error instanceof AdminError) return { ok: false, message: error.detail };
    throw error;
  }
}

export async function purgeCache(_: ActionState, form: FormData): Promise<ActionState> {
  try {
    const tenant = field(form, "tenant", UUID);
    return await perform("POST", `/admin/v1/tenants/${tenant}/cache/purge`, undefined, "Cache purged.", `/t/${tenant}/tenant`);
  } catch (error) {
    if (error instanceof AdminError) return { ok: false, message: error.detail };
    throw error;
  }
}
