import "server-only";

// Build-time lists of the pages to pre-render, read from the recorded snapshot through the same
// admin URL the pages use (answered by showcase/runtime.cjs).

const ADMIN = "http://127.0.0.1:8081";

async function get<T>(path: string): Promise<T> {
  const response = await fetch(ADMIN + path);
  if (!response.ok) throw new Error(`showcase snapshot has no ${path}`);
  return (await response.json()) as T;
}

export function showcaseTenant(): string {
  const id = process.env.SHOWCASE_TENANT;
  if (!id) throw new Error("SHOWCASE_TENANT is not set");
  return id;
}

export async function tenantParams() {
  return [{ tenant: showcaseTenant() }];
}

export async function decisionParams() {
  const t = showcaseTenant();
  const { decisions } = await get<{ decisions: { request_id: string }[] }>(`/admin/v1/tenants/${t}/decisions?limit=200`);
  return decisions.map((d) => ({ tenant: t, id: d.request_id }));
}

export async function routeParams() {
  const t = showcaseTenant();
  const { routes } = await get<{ routes: { name: string }[] }>(`/admin/v1/tenants/${t}/routes`);
  return routes.map((r) => ({ tenant: t, name: r.name.split("/") }));
}

export async function runParams() {
  const { runs } = await get<{ runs: { run_id: string }[] }>("/admin/v1/evaluations/runs?limit=200");
  return runs.map((r) => ({ run: r.run_id }));
}
