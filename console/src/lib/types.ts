export type Whoami = {
  kind: string;
  role: "operator" | "tenant_admin" | "viewer";
  tenant_id: string | null;
  expires_at: string | null;
};

export type Tenant = {
  id: string;
  name: string;
  status: string;
  classification_floor: string;
  allowed_regions: string[];
  created_at: string;
};

export type Candidate = { model: string; status: string; rank?: number | null };
export type Attempt = { model: string; outcome: string; status?: number };

export type Decision = {
  request_id: string;
  ts: string;
  strategy: string;
  policy_version: string | null;
  chosen: string | null;
  reason_code: string;
  classification_inputs: { floor: string; requested: string; effective: string };
  top_candidates: Candidate[];
  route: string | null;
  route_version: number | null;
  candidates: Candidate[];
  inputs: Record<string, unknown>;
  attempts: Attempt[];
  shadow: { policy: string; chosen: string | null; reason_code?: string }[] | Record<string, unknown> | null;
};

export type UsageRow = {
  key: string | null;
  requests: number;
  errors: number;
  input_tokens: number;
  output_tokens: number;
  cost_usd: string;
  estimated: number;
  /** Successful requests only; null when there were none. */
  latency_p50_ms?: number | null;
  latency_p95_ms?: number | null;
};

export type Usage = { group: string; since: string; until: string; rows: UsageRow[] };

export type Budget = {
  scope: string;
  period_start: string;
  limit_usd: string;
  mode: string;
  soft_alert_ratio: string;
  reserved_usd: string;
  spent_usd: string;
  headroom_usd: string;
};

export type Model = {
  alias: string;
  provider: string;
  upstream_model: string;
  privacy_tier: string;
  region: string | null;
  context_window: number;
  max_output_tokens: number;
  capabilities: string[];
  enabled: boolean;
  priced: boolean;
  input_per_mtok: string | null;
  output_per_mtok: string | null;
  max_concurrency: number | null;
  tokens_per_minute: number | null;
};
