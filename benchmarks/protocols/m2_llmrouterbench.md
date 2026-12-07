# M2 pre-registration — E2/E4 on LLMRouterBench (performance-cost)

**Status:** frozen before any routing experiment was run (committed ahead of `nexus.routing`
experiment code). Any later change is listed under *Deviations* with its reason and date.
Design references: ROUTING_ENGINE_DESIGN §2.3, §3B, §5, §7, §8; EVALUATION_STRATEGY §1, §3.

## 1. Data

- Suite: LLMRouterBench @ `b95870f9e6`, performance-cost configuration. Provenance and licence:
  [data/manifests/llmrouterbench.json](../../data/manifests/llmrouterbench.json).
- Loader: `nexus.evaluation.data.load_llmrouterbench`, `cost_policy="impute_median"` (primary).
  τ²-bench is dropped (no gpt-5-chat results upstream). Result: 12,166 items × 13 models over 9
  source benchmarks; scores are binary except ArenaHard ({0, 0.5, 1}).
- **Prior exposure (disclosed):** while validating the loader, per-model mean score and mean cost
  over *all* items (all future splits pooled) were printed. No per-split, per-item or
  router-related outcome was examined. Reference selection still happens on `dev` in code.

## 2. Clustering and splits

- Embeddings: all-MiniLM-L6-v2 ONNX (U-02 provisional), mean pooled, L2 normalised, prompt
  truncated to 256 tokens (the model's limit; the design's 512 is not reachable with this model).
- Clusters: single linkage over (a) identical normalised prompts (NFKC, casefold, collapsed
  whitespace) and (b) cosine ≥ **0.90**. The threshold was fixed after inspecting cluster
  structure only (sizes, source mix and a few prompt pairs; no scores or costs): at 0.90 the
  largest cluster has 9 items, 1 cluster spans two sources, and it groups templated paraphrase
  families (e.g. the same SimpleQA question for different years) that 0.95 splits apart. The
  lower threshold is the more conservative choice against leakage.
- Splits: whole clusters, stratified by source (cluster majority), seed **20261207**:
  train 45 % · dev 15 % · calib 15 % · test 15 % · **sealed 10 %**. The sealed split is
  **never loaded by any M2 experiment**; its item ids are only recorded for a later release check.

## 3. Router (kNN, algorithm B)

- Index = `train` only; prior $\bar s_m$ and mean costs = `train` only.
- $\hat q_m(x)$ = ESS-weighted, prior-smoothed kNN mean (§3B), $w_i=\exp(\cos/T)$.
- $\hat c_m(x)$ = the same smoothed kNN estimator applied to recorded per-item cost.
- Hyperparameters chosen on `dev` by mean Brier score of $\hat q$ over all models:
  $k\in\{10,25,50,100\}$, $T\in\{0.02,0.05,0.1\}$, $\beta\in\{1,5,20\}$ (36 configurations).
- Reference model $r$ = highest mean score on `dev`. $\tilde c = \hat c/\bar c_r$ with
  $\bar c_r$ = reference mean cost on `train`.
- Policy $\pi_\mu(x)=\arg\max_m \mu\hat q_m - \tilde c_m$; ties broken by lower $\tilde c$,
  then model order. μ grid: 40 log-spaced values from 10³ down to 10⁻³.

## 4. Learn-then-Test calibration (all certified policies)

- α = **0.95**, δ = **0.05**. Statistic per item $d_i = q_{\pi,i} - \alpha\,q_{r,i}$.
- Test: one-sided lower bound $\bar d - t_{G-1,1-\delta}\,\widehat{SE}$, cluster-robust SE
  (ratio estimator over the G clusters in `calib`); pass iff bound ≥ 0.
- Fixed-sequence order: element 0 is always the reference policy itself, then the family from
  most to least conservative; stop at the first failure; μ* / policy* = last pass; if element 0
  fails, the certified policy is the reference model (reported).
- Families: **router** = [reference, π_μ for μ descending]; **hull** = randomised mixtures along
  the upper convex hull of single-model (mean cost, mean score) points on `dev`, from the
  reference vertex down to the cheapest vertex, mixing weight step 0.02, per-item expected
  score and cost computed analytically; **best single** = hull vertices in descending dev cost.

## 5. Primary endpoint (E2) and decision rule

- Primary: $\Delta = C_{\text{test}}(\text{hull}^\*) - C_{\text{test}}(\text{router}^\*)$, mean
  USD per item on `test` (positive favours the router), each policy certified on `calib`.
- Uncertainty: paired, source-stratified **cluster bootstrap, B = 2000**, resampling `calib` and
  `test` clusters independently and **re-running Learn-then-Test for both families inside every
  resample** (EVALUATION_STRATEGY §1.3). 95 % percentile CI.
- Suite verdict: **supported** iff the 95 % CI lies entirely above 0; **not supported** iff it
  lies entirely below 0 or the point estimate ≤ 0; otherwise **inconclusive**. Holm across
  suites is trivial with one suite. **G1 cannot be decided in this authorisation**: it needs
  ≥ 2 suites (the second suite is deferred by the M2 time-box).
- Reported alongside, never substituted: each certified policy's achieved test QR (item-pooled
  micro average; per-source QR also reported), relative cost reduction vs reference, μ*.

## 6. E4 (target coverage)

R = **200** re-splits of the `calib ∪ test` pool by cluster (source-stratified, 50/50, seeds
1…200); kNN index, hyperparameters and reference stay fixed. For each: re-run Learn-then-Test
on the new calib half for router and hull; record test $D(\text{policy}^\*) \ge 0$.
Criterion: coverage point estimate ≥ 1 − δ = 0.95, with Clopper-Pearson 95 % CI and mean
excess QR − α reported.

## 7. Exploratory (labelled as such)

Baselines reference, cheapest, best single (certified) and oracle frontier; per-source QR;
Brier/ECE of $\hat q$; cost-prediction MAPE per model; the `as_recorded` cost sensitivity
analysis; hyperparameter sensitivity on `dev`.

## 8. Deferred by the time-box (reported, not hidden)

E1 (RouteLLM-MF reproduction), E3 beyond the dev grid, a second G1 suite, the rule router
(algorithm A), leave-one-dataset-out, RouteLLM-MF baseline.

## Deviations

All recorded **2026-12-07, before any routing experiment ran on LLMRouterBench** (no E2/E4 or
router outcome had been computed on real data). They follow two independent pre-run reviews
(statistical methodology; code correctness) and the synthetic end-to-end tests. Where one
supersedes a rule above, this section wins.

1. **Cost imputation after splitting, train donors only** (§1). The median for an invalid
   (source, model) cost record is computed from valid *train* records only, so test and sealed
   data cannot influence any fitted value. Previously medians pooled all items.
2. **μ grid: 200 log-spaced values** from 10³ to 10⁻³ (§3), instead of 40. The 40-point grid
   (≈1.43× per step) handicapped the router relative to the hull's 0.02 mixing steps; on the
   synthetic fixture it widened the bootstrap CI enough to cross zero. Fixed-sequence testing
   carries no multiplicity penalty for a denser grid; the number of policies tested is reported.
3. **E4 criterion against the pool-level constraint** (§6). With 50/50 complementary halves
   of a fixed pool, the held-out half's D is anticorrelated with the calibration half's, so
   P(held-out D ≥ 0) ≈ Φ(1.645/√2) ≈ 0.88 even for a correct procedure. The primary E4 coverage
   is therefore P(D_pool(policy*) ≥ 0), treating the pool as the finite population; held-out
   half coverage is reported as secondary. The Clopper-Pearson interval is labelled as
   conditional on the pool (re-splits are not independent). Uncertified repeats (which fall back
   to the reference and pass trivially) are counted and reported.
4. **Verdict precedence** (§5): *supported* requires the CI's lower end > 0 **and** a positive
   point estimate; any non-positive point estimate is *not supported*.
5. **Best single** (§4, exploratory): the family is the dev Pareto frontier (all non-dominated
   models) in descending dev cost, as ROUTING_ENGINE_DESIGN §7 states, not hull vertices only.
6. **Determinism**: similarities are computed in float64; kNN neighbours use a total order
   (similarity descending, then lowest index), so ties at the k boundary are machine-independent.
   Reference ties (equal dev score) go to the lower dev cost.
7. **Added exploratory outputs**: nearest-train-similarity quantiles of test items and a
   near-duplicate sensitivity (Δ recomputed on test items whose nearest train item has cosine
   < 0.80, same certified policies); cost MAPE excludes invalid-cost cells.
8. **Disclosed scope of inference**: the E2 bootstrap is conditional on the fixed train/dev fit
   (index, hyperparameters, reference, hull vertices) and is a percentile interval of a
   statistic with a selection step inside, which has no general coverage guarantee.
9. **Provenance**: every run verifies the loaded files against the committed manifest, refuses
   dirty trees (or writes `-dirty` runs to `benchmarks/scratch/`), and records the split hash.
