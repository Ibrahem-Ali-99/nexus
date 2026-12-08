# NEXUS — Evaluation & Benchmarking Strategy

**Status:** Draft v2 · First MEASURED results: M2 E2/E4 on one public suite ([benchmarks/README.md](../benchmarks/README.md#results)). Every number in this repository must be labelled either **TARGET** (a goal) or **MEASURED** (with a link to the run artefact). Unlabelled numbers are a review blocker.

## 1. Principles

1. **Reproducibility:** every result = `(git SHA, dataset hash, config, seed, hardware spec)` → stored in `benchmarks/results/<run-id>/` with raw per-item outputs, not just aggregates.
2. **Pre-registration:** success criteria for experiments are written in [ROUTING_ENGINE_DESIGN.md §8](ROUTING_ENGINE_DESIGN.md) before running them.
3. **Uncertainty:** report 95 % confidence intervals from a **cluster/stratified bootstrap** (≥ 1,000 resamples; clusters = source dataset × near-duplicate cluster, and session for multi-turn) — item-level resampling understates variance. Paired comparisons resample the same clusters for both arms. Where a reported number depends on a calibrated μ, calibration is **re-run inside each resample** (or the repeated-split design of E4 is used) so selection variance is included.
4. **Strong baselines:** always include the non-routing convex hull and best-single-model, not only "always strongest" (definitions in ROUTING_ENGINE_DESIGN §7).
5. **No leakage:** four-way cluster-level splits (train/dev/calib/test, ROUTING_ENGINE_DESIGN §5); test clusters never enter kNN indices, priors, calibration or hyperparameter selection; a sealed final test set is touched once per release.
6. **One primary endpoint per experiment**, pre-registered, with Holm correction across suites; everything else is labelled exploratory.
7. **Mocked upstreams for systems benchmarks:** gateway performance is measured against the deterministic mock provider so results reflect NEXUS, not provider variance.

## 2. Datasets

| Purpose | Data | Notes |
|---|---|---|
| Routing method validation | Public precomputed routing datasets (used: LLMRouterBench, AutoBench ARB 2026-10; rejected on licence/completeness: RouterBench, SPROUT, xRouteBench, RouterArena, RouterEval, RouteLLM releases) | ~$0 inference; check licences (U-07); older model sets; small or judge-scored suites have low power |
| Realistic routing evaluation | A NEXUS "reference workload": curated mix of open datasets (math with exact answers, code with unit tests, extraction with schemas, open-ended chat judged by rubric) run against current models | Inference cost estimated and approved before running; responses cached and versioned so the run is paid for once |
| Tenant evaluation | Tenant-uploaded items | Per-tenant reports; never mixed into global data |
| Guardrails | Public PII and prompt-injection benchmark sets + synthetic hard negatives | Licences checked |
| Cache correctness | Paraphrase pairs with known same/different answers + sampled real near-duplicates | Labels via exact answer or judge + human spot check |

## 3. Routing metrics

| Metric | Definition |
|---|---|
| **Quality retention** QR | $\bar q(\pi)/\bar q(r)$ on test split, $r$ = reference (highest `dev` quality); reported overall **and per task family** with the worst family highlighted |
| **Cost reduction** CR | $1 - \bar c(\pi)/\bar c(r)$; reported vs reference *and* vs the non-routing hull at equal QR |
| **Cost at target** $C@\alpha$ | Test-set mean cost of the policy with $\mu^\*$ **fixed on `calib`** by Learn-then-Test, reported together with the QR it actually achieves on test. Primary headline metric. (A frontier swept on test is reported only as an "oracle-μ" diagnostic.) |
| **Frontier AUC** | Area under quality-vs-normalised-cost curve |
| **APGR** | Average performance gap recovered (RouteLLM) — enables comparison with literature |
| **CPT(x %)** | Fraction of calls to strong model needed to reach x % of its quality (two-model slices) |
| **Routing accuracy** | Fraction of items routed to a model within ε of the oracle's quality at ≤ its cost; plus confusion vs oracle choice |
| **Regret** | $\mathbb{E}[\mu q - \tilde c]_{\text{oracle}_\mu} - \mathbb{E}[\mu q - \tilde c]_{\pi_\mu}$ at each μ |
| **Target coverage** | Fraction of R ≥ 200 independent re-split/re-calibrate runs where test $D(\mu^\*)\ge 0$ (E4), with Clopper-Pearson CI; plus mean excess QR − α |
| **Calibration** | Reliability diagram and ECE for $\hat q$ |
| **Cost-prediction error** | MAPE of $\hat c$ per model (output length incl. reasoning tokens) |

## 4. Systems benchmarks

| Benchmark | Method | Metrics | Baselines |
|---|---|---|---|
| Gateway overhead | Mock provider with fixed 60 ms TTFT & fixed token rate; client and gateway on separate cores/hosts; warm-up then 10-min runs at 50/100/300/500 RPS | Overhead = gateway latency − mock latency (p50/p95/p99); CPU/RSS | Direct-to-mock; LiteLLM proxy (pinned safe version) with comparable config — same method as public benchmarks for comparability |
| Routing decision latency | Microbenchmark + in-situ span timing; index sizes 1k/10k/50k | p50/p99 | Static routing |
| Streaming concurrency | N concurrent SSE streams of 500 tokens at 50 tok/s | Max concurrent streams before p99 inter-token delay > 50 ms added | Direct-to-mock |
| Throughput | Non-streaming saturation | Max RPS at < 1 % errors | — |
| Cache effectiveness | Replay workloads with controlled duplicate/paraphrase rates | Hit rate, **false-hit rate**, latency saved, cost saved | No cache; exact cache |
| Provider failure recovery | Fault injection: hard down, 50 % 5xx, latency ×10, 429 storms, mid-stream drop | Success rate, added latency, time-to-open/close circuit, privacy violations (must be 0) | No breaker (retries only) |
| Budget/rate-limit correctness | Concurrent bursts at limit boundary | Max overspend vs theoretical bound; false rejections | — |

Hardware for published systems numbers: documented exactly (CPU model, cores, RAM, OS, container limits). **Reference configuration: gateway container limited to 4 vCPU / 8 GB** on a host with spare cores for the load generator and mock provider (the 16 GB host in ARCHITECTURE §9.1 runs the whole stack).

**Payload profiles.** Overhead and throughput are reported per profile — *small* (≈ 500 input tokens), *medium* (≈ 8k), *large* (≈ 64k, multi-turn with tools) — and per request class — *passthrough* (concrete model, no classification), *routed* (embedding + router), *routed + PII detection* — since NF-1/NF-3 targets differ by class.

## 5. Tenant isolation evaluation

Automated suite with two tenants A and B; for every API, cache, log query, decision lookup, eval dataset and routing index: assert A cannot read/infer B's data. Includes RLS bypass attempts (missing session variable, crafted IDs), cache key collision attempts, and timing check that a B cache entry does not speed up A's identical request. Metric: number of violations (target **0**, hard gate).

## 6. Security / guardrail effectiveness

| Control | Metric | Data |
|---|---|---|
| PII detector | Precision/recall/F1 per entity type; classification error leading to wrong tier (false-negative rate is the critical one) | Labelled PII sets |
| Injection classifier | TPR at fixed FPR (1 %, 5 %); latency | Public injection/jailbreak sets + benign hard negatives |
| Privacy-tier enforcement | Violations under fault injection and property tests | Generated |
| Abuse controls | Overspend bound, rate-limit leakage | Load tests |

## 7. Regression testing (CI)

- **Fast gate (every PR):** unit/contract/isolation tests; router regression on a small frozen eval subset (≤ 2 min, using cached model responses — no live calls).
- **Full gate (router policy change / nightly):** full gate eval sets; fails if $C@\alpha$ worsens by > tolerance (default 5 % relative, judged by paired cluster-bootstrap CI rather than point estimate), if the Learn-then-Test procedure no longer certifies α, if any task family falls below its floor, or if calibration ECE worsens beyond tolerance. Gate sets are refreshed periodically and the sealed release test set is never used by the gate, to avoid policies overfitting to the gate.
- **Performance gate (nightly):** overhead p99 regression > 20 % vs main fails the job.
- Results posted as CI artefacts; trend tracked in `benchmarks/history.csv`.

- **Implemented (M7, ADR-024):** `python -m nexus.evaluation.experiments run <config> [--fail-on-regression]` and `compare <baseline-run> <candidate-run> --arm <arm>` (exit 3 on regression). Verdicts come from paired, family-stratified bootstrap intervals and Clopper-Pearson intervals, Bonferroni-adjusted over arms, never from point estimates. LtT certification and family floors are not implemented yet.

## 8. Online evaluation

- **Shadow mode** (RT-5): candidate policy decisions logged next to the active policy. It measures **disagreement rate and predicted** cost/quality change only — realised quality of unchosen models is not observable online. Implemented in M7 as tenant shadow policies (ADR-024): agreement with a Clopper-Pearson interval and a cost delta labelled PREDICTED.
- **Sampled judging** (EV-5): configurable sampling with consent; the judge is itself an egress destination and must satisfy the item's classification and region constraints (otherwise the item is not sampled). Paired reference calls (ROUTING_ENGINE_DESIGN §2.3) give the online target. Window size is chosen from observed variance for a stated detection power; at low volume only alerting runs. Consenting tenants are not a random sample of traffic — results are reported per tenant, not pooled as "the" production quality.
- **A/B experiments** (P2): randomised assignment by tenant-chosen unit (key/session), sequential testing with pre-declared metrics and stopping rules.
- **Off-policy evaluation** (P2): clipped/self-normalised IPS and DR estimates from logged propensities of the exploring policy, with effective sample size; declared infeasible below a minimum count of judged explored samples.

## 9. Reporting template

Each report includes: question, pre-registered criterion, data (with hashes), configuration, baselines, results table with CIs, frontier plot, failure analysis (where the router lost most quality), threats to validity, and a one-line verdict (**supported / not supported / inconclusive**).

## 10. Threats to validity (standing list)

- Public datasets use older models; results may not transfer.
- LLM-judge bias (self-preference, verbosity, position); mitigated, not eliminated.
- Benchmark contamination of evaluated models.
- Price changes alter cost rankings; costs are recomputed from the `price` table version used.
- Mock-provider benchmarks omit network variability and TLS to real providers.
