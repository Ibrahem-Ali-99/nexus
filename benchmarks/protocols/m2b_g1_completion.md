# M2b pre-registration — second G1 suite and routing-validation completion

**Status:** frozen before any M2b experiment ran and before any outcome of the second suite was
examined. Later changes go under *Deviations* with date and reason. The original M2 protocol
([m2_llmrouterbench.md](m2_llmrouterbench.md)) and the original G1 rule are **unchanged**; this
document adds experiments and states how G1 is decided with two suites.

## 0. Evidence status of each analysis

| Analysis | Suite 1: LLMRouterBench | Suite 2: AutoBench ARB 2026-10 |
|---|---|---|
| G1 primary (original pipeline, pooled constraint) | done in M2 (confirmatory) | **confirmatory** |
| Per-family quality floors | **exploratory** (motivated by M2 test results) | **confirmatory secondary** |
| Rule router baseline | exploratory | confirmatory secondary |
| Cost-predictor study | exploratory (motivated by M2 test results) | confirmatory secondary |
| Hyperparameter sensitivity | exploratory | exploratory (descriptive) |
| HLE degradation diagnosis | exploratory | n/a (no HLE) |

Suite-1 analyses informed by its M2 test results are labelled exploratory everywhere. Their
confirmation, where possible, comes from suite 2, which is independent data. Both suites' **sealed
splits stay unread**.

## 1. Suite 2 data

- Source: `AutoBench/router-benchmark-2026-10`, commit `fd62968b8c`, CC-BY-4.0.
  Provenance: [data/manifests/autobench_arb_2026_10.json](../../data/manifests/autobench_arb_2026_10.json).
- Files used: `questions.csv` (prompt text and `intended_skill`), `matrix.csv` (score, billed
  cost, tokens) and `pool.json` (the 20 answer models). Model answers are **not** used.
- Models: the 20 `answer_models` of `pool.json`. Rows for other models are ignored.
- Items: questions with a score for all 20 models (complete-case, as in M2); drops are counted.
- Quality: the judge-committee mean score on a 1–5 scale, mapped linearly to `(s − 1) / 4` in
  [0, 1]. **Disclosed deviation** from the P(acceptable) label definition (ROUTING §5): no
  human-label mapping exists for this suite. QR on suite 2 is therefore a ratio of mean rescaled
  judge scores.
- Cost: billed USD per cell. Cells with cost ≤ 0 are flagged invalid and imputed by the
  (family, model) median of valid **train** cells (as in M2 Deviation 1).
- Family / stratum: `intended_skill` (5 values).
- **Cross-suite dedup:** suite-2 items whose cosine similarity to any suite-1 item is ≥ 0.90
  are dropped (counted).
- Before writing this protocol, only structure was inspected: columns, the 1–5 scale, missing
  cells per model, zero-cost counts and the family labels. **No per-model or per-item score or
  cost statistic was computed.**
- Known threats to validity:
  - 14 of the 20 answer models are also judges (self-preference bias is possible).
  - Prompts are long and open-ended, with 256-token embedding truncation.
  - The suite is small (about 230 items). With M2 fractions the test split has about 35 items, so
    **power is low**.

## 2. G1 primary analysis on suite 2 (confirmatory)

The **identical** M2 pipeline (`M2Config` defaults; protocol m2 §2–§5 plus its Deviations 1–9),
with these differences:
- suite-2 data and families;
- k values above the train size are capped to the train size by the existing code path.

Same fractions (45/15/15/15/10, sealed 10 %), same seed 20261207, α = 0.95, δ = 0.05, B = 2000.

## 3. G1 decision rule with two suites (operationalises the original rule; not a change)

Original rule (ROUTING §8): the paired cluster-bootstrap 95 % CI of the cost difference excludes
0 in favour of kNN on ≥ 2 suites, after Holm.

- Per-suite p-value: two-sided percentile-bootstrap p, computed as
  `p = min(1, 2·min((#{Δ* ≤ 0} + 1)/(B + 1), (#{Δ* ≥ 0} + 1)/(B + 1)))`, using the same
  bootstrap draws as the reported CI. Suite 1's p comes from re-running the committed M2
  pipeline. That run is deterministic, and it must reproduce the committed point estimate and
  CI exactly, or the run is invalid.
- Holm at family-wise 0.05 over the two suites: reject the smaller p if ≤ 0.025, then the
  larger if ≤ 0.05.
- **PASS** iff both suites are rejected by Holm **and** both point estimates are > 0.
- **FAIL** iff either suite's original verdict is *not supported* (point ≤ 0, or CI entirely
  below 0).
- **INCONCLUSIVE** otherwise.

## 4. Strengthened constraint: per-family quality floors (secondary)

- Constraint: pooled QR ≥ α = 0.95 **and** every family's QR ≥ α_floor = **0.90**.
- Families:
  - suite 1: the source benchmark;
  - suite 2: `intended_skill`.
  - Families with fewer than 20 calib items are merged into one group, `small`. The merged
    group is kept even if it stays under 20.
- Certification is an intersection–union test. At each step of the fixed sequence, a policy
  passes iff the one-sided δ-level cluster-robust lower bound is ≥ 0 for the pooled statistic
  `q − α·q_r` **and** for each family's statistic `q − α_floor·q_r` (each on that family's calib
  items). This is valid at level δ without multiplicity correction. A family's bound uses only
  clusters containing that family's items.
- Applied **identically** to every certified family of policies: router (single μ), hull,
  best single and rule router. The bootstrap re-certifies under the same rule.
- Reported per suite: Δ (hull − router) with CI and verdict (same rule as M2); per-family QR
  and cost of every certified policy.
- A "strengthened G1" is computed with the §3 rule on the floor-constrained Δ. It is
  **secondary** and never replaces the primary G1 verdict.

## 5. Rule router baseline (algorithm A) (secondary)

- A static task-family → model map. Families are as in §4 but unmerged. The family tag is
  given to the rule router as known. In production it comes from route configuration; here it
  is the benchmark label, which **favours** the baseline.
- Policy at target a: for each family, the cheapest model whose **dev** family mean score is
  ≥ a × the reference's dev family mean. If no model qualifies, the reference is used.
- Ordered family: [reference, a = 1.00, 0.99, …, 0.50].
- Certified by the same Learn-then-Test, under the pooled constraint and under floors.
- Comparison: Δ = cost(rule*) − cost(router*) with a paired bootstrap CI, as in E2. The router
  "beats the rule baseline" on a suite iff the CI lies above 0.

## 6. Cost-prediction study

- Candidate cost estimators, each fitted on train only:
  - **C0** the current smoothed kNN mean;
  - **C1** the per-model train mean (no kNN);
  - **C2** smoothed kNN mean of log cost, exponentiated with a per-model log-variance correction;
  - **C3** smoothed kNN median of neighbour costs.
- Metrics on **dev**:
  - MAE in reference-cost units, `mean|ĉ − c| / c̄_r` (selection metric);
  - MAPE (as in M2);
  - per-model bias `mean(ĉ) − mean(c)`;
  - Spearman rank correlation of ĉ with c, per model.
  - Cells with invalid cost are excluded.
- Diagnosis, descriptive: per-model coefficient of variation and skew of cost; share of cost
  variance explained by prompt tokens versus completion tokens; whether MAPE is dominated by
  small-cost cells.
- Adoption rule: an alternative estimator is adopted only if it lowers dev normalised MAE by
  ≥ 10 % relative to C0. Otherwise C0 stays.
- Evidence status:
  - Suite 1: E2 is re-run with the adopted estimator as **exploratory**.
  - Suite 2: the same rule picks the estimator on suite-2 dev, and E2 with it is a **secondary**
    analysis. G1 primary always uses C0.

## 7. Hyperparameter sensitivity (E3, exploratory)

- Extended grid: k ∈ {10, 25, 50, 100, 200, 400} (capped at train size), T ∈ {0.02, 0.05,
  0.1, 0.2}, β ∈ {0.5, 1, 5, 20}.
- Reported: dev Brier for all 96 configurations, and E2 point Δ with CI on test for each
  configuration within 1 % of the best dev Brier, plus the M2-selected configuration and the
  extended-grid best.
- The grid boundary is flagged if the extended-grid best has k = 400 or T = 0.2.
- Robustness statement:
  - "insensitive" iff every reported configuration's Δ point estimate has the same sign as the
    primary and its CI excludes 0;
  - otherwise "sensitive", naming the configurations that differ.

## 8. HLE degradation diagnosis (suite 1, exploratory)

The diagnostics run on **dev** first; test numbers are reported alongside and are labelled
test-informed. The diagnosis must distinguish four candidate causes, in both directions:
evidence for a cause and evidence against it.

1. **Data scarcity:**
   - HLE's share of train;
   - mean effective support n_eff, and the share of same-source neighbours, for HLE vs other
     queries;
   - a learning curve: dev Brier for HLE with 25 / 50 / 100 % of train.

   Indicated if HLE Brier still falls by > 2 % relative from 50 % → 100 % **and** HLE support
   or same-source share is below the other families' median.
2. **Prediction failure (discrimination):** per-model AUC of q̂ for HLE vs other families
   (binary labels). Indicated if the median per-model AUC on HLE is < 0.60.
3. **Calibration limitation:** per-model calibration-in-the-large on HLE, `mean(q̂) − mean(s)`.
   Indicated if the median |bias| is > 0.05, or if q̂ overestimates the cheap models chosen by
   the router.
4. **Distribution shift:**
   - nearest-train similarity of HLE dev/test vs HLE train (two-sample Kolmogorov–Smirnov);
   - reference score of HLE in train vs dev vs test (difference with a 95 % CI).

   Indicated if KS p < 0.01, or if the score difference CI excludes 0.

Also quantified: **objective-induced trade-off**. Under the pooled linear constraint each
item's contribution is `q_π − α q_r`. HLE's low reference accuracy (0.26) makes HLE losses
cheap to the pooled constraint. This is reported as the share of the router's pooled-D slack
consumed per family.

## 9. Router vs baselines under identical constraints

For each suite and each constraint (pooled; floors), the table reports every certified policy:
router, hull, best single, rule, and always-reference. It gives test cost, QR and per-family
QR, plus Δ versus the router with a paired bootstrap CI. All policies are certified on the same
calib data by the same code. Only §3 decides G1; every other comparison here is secondary.

## 10. Reproducibility

- Every run writes `benchmarks/results/<run-id>/`, verifies data against the committed
  manifests and refuses dirty trees.
- No paid API calls.
- Sealed splits are never loaded.

## Deviations

_None yet._
