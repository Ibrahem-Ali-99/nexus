# NEXUS — Project Vision

**Status:** Planning (no application code yet) · **Last updated:** 2026-12-07

## 1. One-sentence pitch

NEXUS is a self-hostable LLM gateway whose core is a **constraint-aware, evaluation-driven router**: for every request it picks the cheapest model that is *predicted* to meet an explicit quality target, while never violating the tenant's privacy, latency, budget and reliability constraints — and it proves, with reproducible offline and online evaluation, how much that saves and how much quality it costs.

## 2. Problem

Teams using LLMs in production face four coupled problems:

1. **Cost.** Sending everything to the strongest model is expensive; sending everything to the cheapest model loses quality. Per-token prices for frontier and small models routinely differ by one to two orders of magnitude.
2. **Unmeasured quality.** Most routing in practice is static ("use model X for feature Y") or keyword-driven. Teams rarely know how much quality they lose when they downgrade a model, because they have no evaluation loop tied to routing decisions.
3. **Policy fragmentation.** Privacy rules ("PII never leaves our VPC"), budgets, and provider outages are handled in different layers, so a fallback can silently send restricted data to a less-trusted provider.
4. **Opaque decisions.** Commercial auto-routers rarely explain *why* a model was chosen, which makes them hard to audit or tune.

## 3. What NEXUS is

| Layer | What it does | Build or integrate |
|---|---|---|
| Gateway | OpenAI-compatible API, streaming, auth, rate limits, budgets, fallbacks, circuit breaking | **Build** a thin core (see ADR-003) |
| Router | Constraint filtering → quality/cost/latency prediction → constrained selection → optional escalation | **Build** — the original contribution |
| Evaluation | Offline benchmark harness, tenant eval sets, regression gates on router changes, online quality monitoring | **Build** the routing-specific parts; reuse public datasets |
| Observability | OTel traces/metrics, routing decision records, dashboards | **Integrate** OpenTelemetry, Prometheus, Grafana; optional Langfuse export |
| Guardrails | PII detection, prompt-injection screening, output policies | **Integrate** existing detectors behind a plug-in interface |
| Serving | Self-hosted open-weight models | **Integrate** vLLM (and Ollama for dev) via OpenAI-compatible APIs |

## 4. What NEXUS is not

- Not a model-serving engine (vLLM does that).
- Not a general LLM-app tracing/prompt-management product (Langfuse/LangSmith do that well; NEXUS exports to them).
- Not a replacement for LiteLLM's 100+ provider catalogue. NEXUS supports a deliberately small set of provider protocols (OpenAI-compatible, Anthropic, Gemini) that cover most real deployments.
- Not an agent framework.

## 5. Differentiation hypothesis (to be validated, not assumed)

Individually, every capability above exists somewhere (see [COMPETITIVE_ANALYSIS.md](COMPETITIVE_ANALYSIS.md)). The hypothesis is that the **combination** below is not available in one self-hostable, auditable system, and that it creates measurable value:

1. **Quality as an explicit, monitored SLO** — the operator states "≥ 95 % of reference-model quality on this route"; the router's multiplier is certified on held-out calibration data with a stated confidence (Learn-then-Test), valid on average over traffic that resembles the calibration data, with per-task-family floors and online monitoring for drift. Competing routers mostly expose a cost/quality *knob* without a stated statistical meaning.
2. **Constraints inside the optimiser** — privacy tier, region, budget, provider health, context length and capabilities are hard constraints of the same optimisation problem, and the same check governs every egress path (fallbacks, judges, embeddings, exporters), so no path can violate policy.
3. **Self-hosted, tenant-specific evaluation loop** — the router's quality estimates are fitted on the tenant's own evaluation data (bootstrapped from public benchmarks) *without that data leaving the operator's infrastructure*, and router-policy changes are gated by regression tests in CI. Training a router on customer eval data is not itself novel (NotDiamond offers it as a hosted service); self-hosting, certification and gating are the difference.
4. **Auditable decisions** — every request stores a routing decision record (candidates, predicted scores, constraints applied, choice, reason). This enables counterfactual analysis and explains behaviour to operators.

**Falsification criterion.** Recent large-scale benchmarks (LLMRouterBench, RouterBench) report that many published routers do **not** beat a well-chosen single model. NEXUS must therefore show, on held-out data with confidence intervals, that its router beats the **non-routing convex hull** of single models (which includes the best single model) at the quality target — on public data *and* on a current-model reference workload. This is a go/no-go gate placed **before** online learned routing is built. If it fails, the project still delivers a policy-safe gateway and an honest evaluation harness, and the documentation will say so.

## 6. Target users

- **Platform/ML-infra engineers** running several LLM-backed features who need cost control and policy enforcement.
- **Regulated teams** that must keep certain data on self-hosted models.
- **Engineering reviewers** (portfolio audience): the repository is meant to demonstrate senior-level design, measurement discipline and production practices.

## 7. Success metrics (targets, not results)

All values below are **targets** to be measured by the methodology in [EVALUATION_STRATEGY.md](EVALUATION_STRATEGY.md). None have been measured.

| Metric | Target |
|---|---|
| **Primary:** cost at α = 0.95 vs. non-routing convex hull (μ fixed on calibration split) | G1: lower cost with paired CI excluding 0 on ≥ 2 independent public suites after Holm correction; G2: the same on the current-model reference workload |
| Cost reduction vs. reference-model routing at α = 0.95 (secondary) | Point estimate ≥ 40 % reported with its CI; the 40 % figure is an aspiration, not a claim, until the CI lower bound supports it |
| Quality target honoured (E4 coverage) | ≥ 95 % of repeated calibrations meet α on test |
| Gateway overhead, passthrough, small payload, p50 / p99 | ≤ 5 ms / ≤ 20 ms |
| Routing decision latency (incl. local embedding), p50 / p99 | ≤ 20 ms / ≤ 60 ms |
| Policy violations (privacy-tier or region breaches on any egress path) in fault-injection tests | 0 |
| Fallback recovery: success rate with one provider fully down | ≥ 99 % of requests that have an eligible fallback |

## 8. Guiding principles

- **Measure, don't claim.** No number goes into a README without a reproducible script and raw data.
- **Fail closed on policy, fail open on optional features.** A guardrail or cache outage must not leak data; a cache outage must not block traffic.
- **Modular monolith first.** Separate deployables only where load or isolation demands it.
- **Integrate before building**, except for the router and evaluation loop, which are the point of the project.
