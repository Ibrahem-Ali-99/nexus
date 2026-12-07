# NEXUS — Adaptive Routing Engine Design

**Status:** Draft v2 (revised after independent review) — the original engineering contribution of NEXUS. All performance statements here are **hypotheses or targets**; none have been measured.

## 1. Goal

Minimise expected inference cost per route while meeting explicitly declared constraints on **quality**, **latency**, **reliability**, **privacy/policy** and **budget**, and make every decision auditable and every claim reproducible.

## 2. Problem formulation

### 2.1 Notation

| Symbol | Meaning |
|---|---|
| $x$ | Request (messages, params, metadata) |
| $\mathcal{M}$ | Candidate models of the route, $\lvert\mathcal{M}\rvert = K$ (typically 2–8) |
| $\mathcal{E}(x) \subseteq \mathcal{M}$ | Models satisfying all **hard constraints** for $x$ |
| $q(x,m) \in [0,1]$ | True quality score of $m$'s response to $x$ (task-dependent: exact match, test pass, normalised judge score) |
| $\hat q_m(x)$ | Predicted quality; $\hat\sigma_m(x)$ its uncertainty; $n_m(x)$ its support |
| $c(x,m)$ | Cost: $p^{in}_m\,t^{in}_m(x) + p^{out}_m\,t^{out}_m(x)$ (USD); predicted $\hat c_m(x)$ uses predicted output length $\hat t^{out}_m(x)$ |
| $\ell(x,m)$ | Latency (TTFT and total); predicted from live health statistics |
| $r$ | Route's **reference model** (usually the strongest candidate) |
| $\alpha$ | Quality target as a fraction of reference quality (e.g. 0.95) |
| $L$ | Latency SLO (ms) |

### 2.2 Hard constraints → eligible set

$m \in \mathcal{E}(x)$ iff **all** hold:
1. `privacy_tier(m) ≥ classification(x)` (ordering `public < zdr < restricted`);
2. $m$ is in the tenant/key/route allow-list and enabled;
3. capability(m) ⊇ required(x) (tools, vision, JSON schema, streaming);
4. `context_window(m) ≥ t_in(x) + max_tokens(x)`;
5. $m$'s deployment is not in the `open` circuit state or `quota_exhausted` state (half-open counts as eligible for the probe fraction only);
6. worst-case cost $p^{in}_m t^{in}(x) + p^{out}_m \cdot \text{out\_cap}_m(x) \le$ remaining hard budget (AC-4), where $\text{out\_cap}$ = `max_completion_tokens` / `max_tokens` if given, else the route's configured output cap (default and maximum), including reasoning tokens for reasoning models;
7. `region(m)` ∈ tenant/route `allowed_regions` (TN-6);
8. predicted p95 latency $\hat\ell^{95}_m(x) \le L$ (soft-to-hard: applied only if at least one candidate satisfies it; otherwise the fastest eligible is kept and the decision is flagged).

Constraints 1–7 (REQUIREMENTS RT-3a/RT-3b) are **never relaxed** — not by fallbacks, escalation, exploration, the route's `default_model`, low-support escalation, artefact-load failure, or cache hits; the default model is just another candidate. The same constraints govern **every** outbound call carrying tenant content, not only routing (judge, verifier, eval runs, embeddings, detectors, exporters — ADR-013, SECURITY §3). Invariants are tested by property-based tests (REQUIREMENTS RT-3, RL-2). If no candidate survives, the error is `503 upstream_unavailable` (with `Retry-After`) when all exclusions are transient (circuit, quota), otherwise `422 no_eligible_model`.

**Routes without labels.** A learned strategy needs labels $s_{i,m}$ for the route's actual candidate models. A candidate without an **admission evaluation** on the route's workload (EV-8) is scored only by its prior and is never chosen over the default on quality grounds; a route where no cheap candidate has labels behaves exactly like `static`. This is stated in the route status API so operators are not misled.

### 2.3 Objective — route-level (aggregate) quality constraint

$$
\min_{\pi}\; \mathbb{E}_x\big[c(x,\pi(x))\big]
\quad\text{s.t.}\quad
\mathbb{E}_x\big[q(x,\pi(x))\big] \ge \alpha\, \mathbb{E}_x\big[q(x,r)\big],
\qquad \pi(x)\in\mathcal{E}(x).
$$

Lagrangian relaxation with multiplier $\mu \ge 0$ gives a per-request rule:

$$
\pi_\mu(x) = \arg\max_{m\in\mathcal{E}(x)} \; \mu\,\hat q_m(x) - \tilde c_m(x),
\qquad \tilde c_m(x) = \hat c_m(x)/\bar c_r
$$

where $\bar c_r$ is the reference model's mean cost on the route, **frozen per policy version** together with a price snapshot (otherwise a price change silently shifts $\mu$). $\mu=0$ ⇒ cheapest; $\mu\to\infty$ ⇒ highest predicted quality. For $K=2$ this reduces to RouteLLM's threshold rule, so RouteLLM is a special case and a natural baseline.

The **reference model** $r$ is the candidate with the highest quality on the `dev` split (not necessarily the most expensive). Where a deterministic policy cannot hit $\alpha$ exactly (QR moves in steps), the policy may randomise between the two neighbouring $\mu$ values; the mixing probability is logged as a propensity.

**Calibration of $\mu$ (offline) — Learn-then-Test.** Picking "the cheapest $\mu$ whose confidence bound passes" from a sweep is a multiple-testing problem (winner's curse). NEXUS instead uses fixed-sequence testing (Angelopoulos et al., *Learn then Test*, 2021) on a **dedicated `calib` split used for nothing else**:

1. Rewrite the constraint linearly: $D(\mu) = \frac{1}{n}\sum_i \big(q(x_i,\pi_\mu(x_i)) - \alpha\, q(x_i,r)\big) \ge 0$. This avoids ratio-estimation bias and is a paired statistic.
2. Order the grid $\mu_1 > \mu_2 > \dots$ (most to least conservative).
3. For each $\mu_j$ in order, test $H_0: D(\mu_j) < 0$ with a **one-sided** level-$\delta$ test ($\delta=0.05$; cluster bootstrap or t-based lower bound). Stop at the first non-rejection.
4. $\mu^\*$ = the last rejected (passed) $\mu_j$. Fixed-sequence ordering controls the error over the whole sweep without Bonferroni.
5. If even $\mu_1$ (the most conservative grid point, which must reproduce the reference policy) fails, **no μ is certified** and the route uses the reference model; this is reported, never silently relaxed.

The procedure is generic over any ordered family of policies (most to least conservative); the hull and best-single baselines are certified by the same code. Randomised mixing between neighbouring grid points is only allowed between two *passed* points; the M2 lab uses deterministic grid points for the router.

The resulting statement is: *with probability ≥ 1−δ over the calibration sample, the average quality of routed traffic is ≥ α × reference quality, provided future traffic is exchangeable with the calibration data.* It is an **average-over-traffic** guarantee, not per request, per tenant slice or under drift — which is why online monitoring (EV-5) and per-family floors (§5) exist.

Online, constraints shrink $\mathcal{E}(x)$ relative to calibration (privacy, budget, open circuits), and the reference $r$ may itself be ineligible. NEXUS therefore (a) calibrates on calibration data **with the route's static constraints applied**, (b) defines QR against the *best eligible reference* when $r$ is excluded and flags such requests in the decision record, and (c) stores a calibrated $\mu^\*(\alpha)$ for a small grid of α values so per-request `quality_target` overrides (within route bounds) use a calibrated multiplier rather than an extrapolation. Transient-constraint effects (circuits, budgets) on realised quality are measured, not guaranteed.

**Online adaptation of $\mu$ (P2, RT-8).** The reference model's quality is unobservable online unless it is called, so NEXUS sends a small random fraction $\varepsilon_r$ of eligible traffic *additionally* to the reference model (only where tenant consent and privacy constraints allow) for paired judge scoring. Projected dual ascent over a window $W$ of paired items:
$$\mu_{t+1} = \max\Big(0,\ \mu_t + \eta\,\tfrac{1}{|W|}\textstyle\sum_{i\in W}\big(\alpha\,q_{r,i} - q_{\pi,i}\big)\Big)$$
(when quality falls short, the bracket is positive and $\mu$ increases toward quality). $|W|$ is sized from the observed variance so a shortfall $\Delta$ is detected with stated power; leaving the calibrated $[\mu_{min},\mu_{max}]$ range **raises an alert and triggers re-calibration** rather than clamping silently. Feasibility depends on volume: at low traffic × 1 % sampling, adaptation is disabled and only alerting runs.

### 2.4 Alternative: per-request constraint

$\pi(x) = \arg\min_{m\in\mathcal{E}(x)} \hat c_m(x)$ s.t. $\hat q_m(x) - z\,\hat\sigma_m(x) \ge \tau$. Easier to explain ("each answer must be predicted good enough") but more conservative (cannot trade easy-query savings against hard-query spend). Both are implemented; which is the default is **unresolved (U-10)** pending experiment E4. For a fair comparison, $\tau$ is mapped from $\alpha$ on `calib` as $\tau = \alpha\,\bar q_r$ and then tuned with the same Learn-then-Test procedure.

### 2.5 Reliability and latency in the objective

- Expected cost and quality account for failures recursively along the fallback chain:
$$c^{eff}(m) = \hat c_m\big[\hat s_m + (1-\hat s_m)\,b_m\big] + (1-\hat s_m)\,c^{eff}(\text{next}(m)),\qquad q^{eff}(m) = \hat s_m\,\hat q_m + (1-\hat s_m)\,q^{eff}(\text{next}(m))$$
  where $\hat s_m$ is the deployment's recent success probability and $b_m$ the expected billed fraction of a failed call (≈ 0 for pre-generation 429/5xx, partial for timeouts and mid-stream drops). The selector uses $\mu\,q^{eff} - \tilde c^{eff}$.
- Health-aware soft penalty in normalised-cost units: $-\,\kappa\cdot\max(0, \hat\ell_m - L)/L$, with $\kappa$ expressed as "fraction of $\bar c_r$ an operator would pay to avoid one SLO-length overrun"; default chosen on `dev` and reported in E6.
- The health snapshot used for a decision is stored in the decision record so offline replay reproduces it.
- Session stickiness (optional, header `x-nexus-session`): for multi-turn conversations, prefer the previous turn's model unless constraints exclude it, to avoid style/format discontinuity. The cost of stickiness is measured in E6.

## 3. Quality predictors (candidate algorithms)

All predictors implement one interface:

```text
predict(features: RequestFeatures, models: list[ModelId]) -> list[QualityEstimate(mean, std, support)]
```

### A. Rule / complexity classifier (baseline, P0)
Heuristic tiers by prompt length, presence of code, number of constraints, keyword lists. Mirrors common gateway "complexity routers". Included because LiteLLM's own benchmark found rule-based complexity routing added little — NEXUS should reproduce or refute that on public data.

### B. kNN embedding router (primary learned algorithm — offline P0; online P1, gated on E2)
- Embed the request (last user turn + truncated system prompt, ≤ 512 tokens) with a **local** sentence-embedding model.
- Retrieve $k$ nearest labelled items $N_k(x)$ from the route's index (tenant data + public data, tenant-scoped).
- Similarity-weighted, prior-smoothed estimate:
$$
\hat q_m(x) = \frac{n_{\text{eff}}\,\bar s^{\,w}_m(x) + \beta\,\bar s_m}{n_{\text{eff}} + \beta},
\qquad \bar s^{\,w}_m(x)=\frac{\sum_{i\in N_k} w_i\, s_{i,m}}{\sum_i w_i},
\qquad w_i = \exp(\text{sim}(x,i)/T)
$$
  where $\bar s_m$ is $m$'s mean on the **train split only**, $\beta$ is a pseudo-count, and support is the **effective sample size** $n_{\text{eff}} = (\sum w_i)^2/\sum w_i^2$ (invariant to the scale of $T$, unlike $\sum w_i$). Uncertainty of the mean: $\hat\sigma^2_m(x) \approx \frac{\sum_i w_i (s_{i,m}-\bar s^{\,w}_m)^2/\sum_i w_i}{n_{\text{eff}}+\beta}$. For binary labels a Beta-Binomial posterior with weighted counts is used instead.
- **Why first:** non-parametric (no training run), updates instantly when new labelled data arrives, interpretable ("8 similar prompts: model A scored 0.9 avg, model B 0.4"), handles $K$ models natively, prior smoothing gives sane behaviour in sparse regions.
- **Risks:** embedding may not capture difficulty (two similar-topic prompts of different hardness); memory grows with data.

### C. Calibrated per-model classifier (P2)
Logistic regression or gradient-boosted trees per model on [embedding (PCA-reduced), length features, task-type, tools present] → $P(\text{acceptable})$; isotonic calibration on the calibration split. Cheap inference, smooth generalisation.

### D. Multi-model matrix factorisation (P2)
Generalisation of RouteLLM-MF: $\hat q_m(x) = \sigma(v_m^\top W e(x) + b_m)$, trained jointly over all models on pointwise scores and/or pairwise preferences. Shares structure across models, so a **new model** needs fewer labelled examples (fit $v_m, b_m$ only).

### E. Cascade with post-hoc verification (P2, non-streaming only)
Call the cheapest eligible model whose $\hat q$ exceeds a low bar; score the response with a verifier $v(x,y)$; escalate if $v<\theta$.
- Verifiers, in order of preference: programmatic checks (JSON schema, unit tests, citation presence), small local judge model, provider log-probability confidence where available.
- Expected cost $= c_1 + c_v + P(\text{esc})\,c_2$; worthwhile only when $P(\text{esc})$ is low and the verifier is cheap and accurate. Latency roughly doubles on escalation; incompatible with token streaming unless the response is buffered (opt-in mode).
- **Leakage rule:** the verifier must not be the same judge used to score evaluation quality.

### F. Contextual bandit (P2, research)
Thompson sampling over the kNN/MF posterior, restricted to $\mathcal{E}(x)$ and to candidates whose lower quality bound is within $\delta$ of the target. Rewards come from sparse, delayed judge sampling — hence research-grade.

**Exploration and off-policy evaluation (P1 groundwork).** A deterministic argmax policy has propensity 1 for the chosen model and 0 for all others, so IPS/DR cannot evaluate any policy that disagrees with it. From M5 the active policy therefore supports a small, tenant-configurable exploration rate (softmax over $\mu q - \tilde c$ among models within a quality margin, with a minimum propensity floor), always inside $\mathcal{E}(x)$. Logged propensities enable clipped/self-normalised IPS and doubly-robust estimates, reported with effective sample size; OPE is declared **infeasible** below a pre-set minimum count of judged explored samples. Shadow mode (RT-5) measures *disagreement and predicted* cost/quality change only — realised quality of unchosen models is not observable online.

### Pre-call confidence escalation (applies to B–D)
If support $n_m(x) < n_{min}$ for every cheap candidate, or $\hat q_m - z\hat\sigma_m$ is below target, choose the route's `default_model` and log reason `low_support`. This is the cheapest form of "confidence-based escalation" and works with streaming.

## 4. Cost and latency prediction

- **Input tokens:** counted locally with the model family's tokenizer when available; otherwise character-based estimate with per-family ratio, flagged.
- **Output tokens:** per-model **truncated mean** $\mathbb{E}[\min(T^{out}, \text{max\_tokens})]$ over the $k$ neighbours (cost is linear in tokens, so a median under-predicts cost for right-skewed, verbose models); a quantile model is used separately for worst-case latency. Output length differs strongly across models, so it must be per-model.
- **Reasoning tokens:** reasoning models bill hidden reasoning tokens as output; these are absent from older public datasets. They are modelled explicitly per model from provider-reported usage, and cost-prediction error (MAPE per model) is reported in every evaluation.
- **Prices:** from `price` table effective at request time; cached-input discounts applied when the provider reports cached tokens.
- **Latency:** EWMA of TTFT and tokens/second per deployment from live traffic (Redis), with predicted total $= \text{TTFT} + \hat t^{out}/\text{tps}$.

## 5. Training data and labels

| Source | Use | Caveats |
|---|---|---|
| Public precomputed routing datasets (RouterBench, LLMRouterBench, RouterEval; RouteLLM's released data) | Offline research, global prior, reproducible headline experiments at ~$0 | Model sets are older than current frontier models (transfer gap); **licences must be checked before redistribution (U-07)** |
| Tenant eval sets (EV-3) | Fit tenant-specific predictors; regression gate | Cost of generating responses for every candidate; judge bias |
| Sampled production traffic (EV-5, opt-in) | Drift detection, online calibration | Only for tenants with content logging consent; delayed labels |
| Admission evals for new models | Cold start: a model becomes eligible for learned routing only after it is run on the route's eval set | Adds operational step (deliberate) |

**Label definition.** All labels are expressed as $s = P(\text{acceptable}) \in [0,1]$ so that tasks are on one scale: binary for exact-match/tests; for open-ended tasks the judge's rubric score is converted to P(acceptable) via a mapping fitted on human labels. Mixing raw rubric scores (which bunch near the top) with pass/fail labels would let the router trade code failures against easy chat wins while still reporting α. Quality retention is therefore reported **per task family**, and a route may declare a per-family floor (worst-family QR ≥ α_floor) enforced with one multiplier per family. Mixing weights of families are pre-registered.

**Judge protocol.** Fixed prompt and version; order-swapped pairwise comparisons; length-controlled comparisons. **Training labels and test scores use different judges** (or a judge ensemble for test), otherwise the router learns and is then rewarded for one judge's biases; headline results must hold under both judges. Human calibration: ~100–200 items **per task family** with reported agreement (Spearman ρ / Cohen's κ). Judge model + version stored with each score.

**Splits.** Items are first clustered (exact hash + embedding similarity at a pre-registered threshold validated by spot checks) and **whole clusters** are assigned once to:
- `train` — kNN index, global priors $\bar s_m$, model fitting;
- `dev` — hyperparameters ($k$, $\beta$, $T$, embedding model), isotonic calibration, best-single and reference selection;
- `calib` — the single certification step of each policy family only: $\mu$ for the router, and the equivalent selection step of baselines 4–5 (Learn-then-Test);
- `test` — reporting only; a sealed final test set is touched once per release.

Public datasets overlap in source benchmarks (e.g. MMLU, GSM8K appear in several), so cross-dataset deduplication precedes **leave-one-dataset-out** evaluation. Items whose cluster appears in a tenant's eval/test set are excluded from the global index used for that tenant. Regression-gate sets are refreshed periodically to prevent policies overfitting to them. Benchmark contamination of candidate models is a standing threat to validity.

## 6. Online serving design

```mermaid
flowchart LR
  F[Feature extraction<br/>tokens, flags] --> EMB[Local embedding<br/>ONNX, CPU]
  EMB --> IDX[In-memory ANN index<br/>per policy version]
  IDX --> QP[Quality predictor]
  F --> CP[Cost predictor]
  H[(Health stats<br/>Redis)] --> LP[Latency/success predictor]
  C[Hard constraints] --> SEL
  QP & CP & LP --> SEL[Selector: argmax mu*q - c~]
  SEL --> RDR[Decision record]
```

- The router is an **I/O-free library**; the gateway passes in features, health snapshot and constraints. The same code path runs in `nexus-eval`.
- Index layout: **one shared, read-only, memory-mapped global index** (public data, train split only) per embedding model, plus small per-tenant/per-route indices; top-k results are merged at query time. Brute-force cosine up to ~50k items per index (≈ 77 MB float32 at 384 dims; float16/int8 if E8 allows), HNSW above that. A memory budget per gateway process is published alongside NF-2; naive per-route × per-version × per-worker copies would multiply memory (e.g. 10 tenants × 3 routes × 2 versions × 4 workers ≈ 18 GB) and are avoided.
- CPU-bound steps (embedding, detectors) run in a bounded thread/process pool with timeouts and input-length caps, never on the asyncio event loop (ARCHITECTURE §4).
- Policies are immutable versioned artefacts (`router_policy`) in **data-only formats** (NumPy `.npz`/safetensors + JSON schema; no pickle/joblib), built server-side from datasets, signed by NEXUS and hash-verified on load (ADR-018). Activation is a per-process pointer swap propagated through Redis pub/sub; instances may briefly run mixed versions (the decision record carries the version). The rollback version is loaded lazily.
- **Decision record** fields: `policy_version`, `strategy`, `mu`, `features_digest`, `health_snapshot`, per-candidate `{q_hat, sigma, n_eff, c_hat, l_hat, eligible, exclusion_reason}`, `chosen`, `reason_code`, `propensity`, `shadow_decisions`.
- **Latency budget (target):** feature extraction 1 ms, embedding 5–15 ms (CPU, small model — to be benchmarked; if missed, options: smaller model, GPU, or caching embeddings of repeated system prompts), search 1–3 ms, scoring < 1 ms.

## 7. Baselines (all evaluated under identical constraints)

1. **Static** — route's configured default model.
2. **Reference** — always the reference model $r$ (highest `dev` quality).
3. **Cheapest** — always the cheapest eligible model.
4. **Best single model** — the cheapest single model $m$ whose one-sided lower bound on $D$ (§2.3, with $\pi\equiv m$) passes at level δ on `calib` — exactly the same confidence rule as the router (the baseline many routers fail to beat).
5. **Non-routing convex hull** — the upper convex hull of single-model (mean cost, mean quality) points computed on `dev`; its policies are randomised mixtures of two neighbouring hull models (per-item expected cost and quality are computed analytically from the mixing weight, so no sampling noise). The mixture family is ordered from the reference model downward in cost and **certified on `calib` by the same Learn-then-Test procedure at α**; E2 compares the two certified policies' test costs and reports each one's achieved QR. **This is the primary comparator**: a router that does not beat the hull adds no value over choosing models by price.
6. **Oracle frontier** — $\text{oracle}_\mu(x)=\arg\max_m \mu\,q(x,m) - \tilde c(x,m)$ using true labels, swept over μ (upper bound; used for regret).
7. **RouteLLM-MF** — on its two-model slices.
8. **Rule/complexity router** (algorithm A).
9. Optional: **vLLM Semantic Router**-style intent classifier configuration.

## 8. Experiments (reproducible; detailed metrics in EVALUATION_STRATEGY)

| ID | Question | Design | Success criterion (pre-registered) |
|---|---|---|---|
| E1 | Does our harness reproduce published results? | Re-run RouteLLM-MF on its released data | Within reported CI / ±2 pp of published APGR |
| E2 | Does the kNN router beat the non-routing hull? | **Primary (pre-registered):** kNN vs convex-hull baseline on $C@\alpha$ (α = 0.95, μ* fixed on `calib`) per suite; Holm correction across suites. A **suite** is one independent public precomputed routing dataset, analysed on its pooled test split (source benchmarks are bootstrap strata). Other algorithms, baselines and LODO folds are exploratory | **G1 (public data):** paired cluster-bootstrap 95 % CI of the cost difference excludes 0 in favour of kNN on ≥ 2 suites after Holm. **G2 (current models):** the same test on the reference workload alone at δ = 0.05 |
| E3 | Sensitivity | Ablate embedding model, k, β, T, feature sets | Report; defaults chosen on `dev` only |
| E4 | Is the quality target honoured? | **Repeated-split design:** R ≥ 200 times re-split calib/test by cluster (re-splits draw from the non-sealed calib∪test pool; train/dev and the sealed final test set stay fixed), refit, re-run Learn-then-Test, record test $D(\mu^\*)$ on a large test split | Point-estimate fraction of runs with test $D\ge 0$ is ≥ 1−δ (Clopper-Pearson CI reported alongside) **and** mean excess QR−α reported as the price of conservatism |
| E5 | Cascade vs router | Offline: run an independent verifier over all cached cheap-model responses; latency simulated from provider profiles (public data has no latency) | Report cost/quality/simulated-latency trade-off; no prior expectation |
| E6 | Cost of constraints | Frontier with privacy subset, stickiness on, latency SLO | Quantify cost premium of each constraint |
| E7 | Health-aware routing | Replay with simulated outage/latency spikes on mock providers | SLO violations and cost vs health-blind router |
| E8 | Online overhead | Benchmark decision latency at 1k/10k/50k index sizes | Meets NF-2 targets or triggers redesign |
| E9 | Adaptation | Synthetic drift (swap a model's quality) with dual-ascent μ **at realistic sampling rates** (e.g. 1 % judged, ε_r paired reference) | Detection delay, recovery time, target violation duration; or a documented "infeasible at this volume" verdict |

**Go/no-go basis.** G1 uses public suites only (method validation). G2 uses E2 on the **current-model reference workload**, not only public data (older models, older prices, mostly short-answer tasks). Public-data results validate the method; they do not establish savings on today's models. A frozen price snapshot is recorded per experiment.

**Negative-result policy:** if E2 fails, the README states so, and the project positions the router as a policy-safe, auditable routing *framework* with an honest evaluation harness rather than claiming savings.

## 9. Risks specific to routing

| Risk | Mitigation |
|---|---|
| Router does not beat the non-routing hull / best single model (documented industry-wide) | E2 runs in M2; the go/no-go gate sits **before** online learned routing (roadmap M3b) |
| No labels for current candidate models | Admission evals (EV-8) are a precondition for learned routing; unlabelled routes behave as `static` |
| Transfer gap: public data uses older models | Report public results as method validation only; tenant evals for real claims |
| Judge bias/noise inflates or hides quality loss | Human calibration subset; multiple judges for headline results; report agreement |
| Distribution drift in production | Sampled quality monitoring, quality SLO alerts, dual-ascent μ, policy re-calibration |
| Embedding latency on CPU | Benchmark early (E8); fall back to smaller model or cached embeddings |
| Gaming / adversarial prompts steering to cheap or expensive models | Constraints still bound cost (budget) and privacy; monitor routing distribution shifts per key |
| Cross-tenant leakage via shared index | Tenant-scoped indices; global index only from public data (TN-5) |
