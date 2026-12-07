# Benchmarks

Offline routing experiments (milestone M2). Every number quoted anywhere in this repository is
labelled **TARGET** or **MEASURED**; MEASURED numbers link to a run directory here.

| Path | Contents |
|---|---|
| `protocols/` | Pre-registrations, committed **before** the experiment they govern runs |
| `results/<run-id>/` | One directory per run, never edited after it is written |

## Reproducing the M2 E2/E4 run

```powershell
uv sync --locked
uv run python scripts/fetch_llmrouterbench.py      # 1,283,503,080 bytes (pinned), SHA-256 verified, then extracted
uv run python scripts/fetch_embedding_model.py     # all-MiniLM-L6-v2 ONNX, SHA-256 verified
uv run python -m nexus.evaluation.m2               # refuses to run on a dirty working tree
```

Sensitivity analysis (exploratory): `uv run python -m nexus.evaluation.m2 --cost-policy as_recorded`.

M2b (second suite and validation completion; also needs the fetch steps above):

```powershell
uv run python scripts/fetch_autobench.py           # AutoBench ARB 2026-10, 6 files pinned to commit fd62968b8c, SHA-256 verified
uv run python -m nexus.evaluation.m2b              # refuses dirty trees; re-runs M2 on suite 1 and must reproduce it exactly
```

The first run embeds all 12,166 prompts on CPU (MEASURED: 82 s on the development machine; the whole primary run took 108 s per its `run.json`) and caches them under
`data/cache/embeddings/` as a plain `.npy` (loaded with `allow_pickle=False`).

## Run directory contents

| File | Contents |
|---|---|
| `run.json` | run id, git SHA and dirty flag, environment and package versions, full config (seed included), data fingerprint, loader report, embedding model revision and embedding hash, sealed-split size and id hash |
| `results.json` | E2 primary endpoint with bootstrap CI and verdict, certified policies, E4 coverage, exploratory metrics |
| `splits.csv` | item id → cluster → split (ids only) |
| `hyperparameters_dev.csv` | the full dev-split hyperparameter grid with Brier scores |
| `per_item_test.csv` | per test item: reference, router and hull outcomes and costs (no prompt text) |

Prompts and model responses are never written to this directory (licence and data-minimisation;
see `data/manifests/llmrouterbench.json`).

## Results

### M2 — E2/E4 on LLMRouterBench (performance-cost), 2026-12-07

All numbers below are **MEASURED** in run
[`m2-impute_median-20261207T165811Z-ce57f907`](results/m2-impute_median-20261207T165811Z-ce57f907/)
(code at `ce57f90`, protocol [protocols/m2_llmrouterbench.md](protocols/m2_llmrouterbench.md)
including its pre-run Deviations, seed 20261207, data verified against the committed manifest).
Costs are the USD per request recorded upstream (result files dated 2025-10 to 2025-11), item-pooled.

**Setup.**
- Data: 12,166 items × 13 models from 9 source benchmarks. 11,800 near-duplicate clusters; the largest has 9 items.
- Splits: train 5,477 · dev 1,825 · calib 1,824 · test 1,823 · sealed 1,217 (sealed never loaded).
- Reference model (highest dev score): gemini-2.5-pro. On test it scores 0.596 at $0.0618 per item.
- kNN hyperparameters chosen on dev: k = 100, T = 0.1, β = 1. k = 100 is the largest value in the grid (see limitations).

**Primary endpoint (E2, α = 0.95, δ = 0.05).** Both policies are certified on calib by Learn-then-Test and evaluated on test.

| Policy (certified on calib) | Test cost / item | Test QR | Cost reduction vs reference |
|---|---|---|---|
| kNN router, μ* = 5.48 | $0.00753 | 0.964 | 87.8 % |
| Non-routing hull: 0.82·gpt-5 + 0.18·qwen3-235b-a22b-2507 | $0.02551 | 0.960 | 58.7 % |
| Best single model (exploratory): gpt-5 | $0.03092 | 0.968 | 50.0 % |
| Always cheapest (exploratory): deepseek-v3-0324 | $0.00076 | 0.711 | — (misses α) |

The hull's cost minus the router's cost is **Δ = $0.0180 per item, 95 % CI [$0.0103, $0.0310]**
(paired, source-stratified cluster bootstrap, B = 2000, re-certified in every resample). That is
29 % of the reference cost [17 %, 50 %].

Verdict for this suite: **supported**. G1 was decided later in M2b with a second suite (see below): **FAIL**.

**E4 (target coverage, R = 200 re-splits of calib ∪ test).** Pool-level constraint satisfied
in 98.5 % of re-splits for the router (Clopper-Pearson [95.7 %, 99.7 %], conditional on the
pool) and 99.5 % for the hull — criterion ≥ 95 % met for both; mean excess QR over α: 0.032
(router), 0.027 (hull). Held-out-half coverage (secondary): 0.900 and 0.885, close to the
≈ 0.88 expected for a correct procedure under that design (protocol Deviation 3).

**Robustness (exploratory).**
- `as_recorded` costs instead of median imputation: Δ = $0.0172 [$0.0093, $0.0293] (run [`m2-as_recorded-20261207T170022Z-d32e2764`](results/m2-as_recorded-20261207T170022Z-d32e2764/); commit `d32e276` is `ce57f90` plus the primary run's artefacts, with no code change).
- Excluding test items whose nearest train item has cosine ≥ 0.80 (1,693 of 1,823 kept): Δ = $0.0179.
- Predicted quality calibration: Brier 0.167, ECE 0.015.
- Predicted cost is poor: per-model MAPE ranges from 64 % to 633 %.
- An oracle using the true labels reaches α at $0.0004 per item. This is a diagnostic upper bound only; it is far below any policy.

**Where the router loses quality (per source, test).** The constraint is on the *pooled*
average, and pooling hides large per-family losses:

| Source | n | QR router | QR hull |
|---|---|---|---|
| hle | 323 | **0.44** | 0.91 |
| swe-bench | 75 | 0.80 | **0.46** |
| aime | 9 | 0.88 | 0.96 |
| gpqa | 29 | 0.88 | 0.83 |
| arenahard | 112 | 0.91 | 0.83 |
| mmlupro | 450 | 0.96 | 1.00 |
| livecodebench | 158 | 1.00 | 1.04 |
| simpleqa | 649 | 1.10 | 0.95 |
| livemathbench | 18 | 1.50 | 1.48 |

The router's saving appears to come partly from trading HLE quality (mean score 0.26 for the reference vs 0.11 for the router) against SimpleQA gains; no attribution analysis was run. SimpleQA is 36 % of test items. The hull loses heavily on SWE-bench instead.

ROUTING_ENGINE_DESIGN §5 handles this with per-family floors, which M2 did not implement. M2b tested them (below): under floors the router certifies nothing but the reference.

**Limitations.**
- One suite only, with the models and prices recorded upstream (transfer gap to current models).
- Inference is conditional on the fixed train/dev fit.
- The percentile bootstrap of a statistic with a selection step inside has no general coverage guarantee.
- k sits at the edge of its pre-registered grid; E3 (sensitivity, M2b) later found k = 100 still best on an extended grid.
- The cost predictor is weak.
- The item-pooled average is dominated by SimpleQA and MMLU-Pro.
- Some sources are very small (AIME 9, LiveMathBench 18 test items).

### M2b — second G1 suite and routing-validation completion, 2026-12-07

All numbers below are **MEASURED** in run
[`m2b-20261207T184749Z-a6f77ec3`](results/m2b-20261207T184749Z-a6f77ec3/)
(code at `a6f77ec`, protocol [protocols/m2b_g1_completion.md](protocols/m2b_g1_completion.md)
including Deviations 1–5, seed 20261207, both datasets verified against committed manifests).

**Disclosure (protocol Deviation 1).** A dirty-tree smoke run printed the suite-2 outcome before
the independent reviews ran. Changes after the smoke run (Deviations 3 and 5) touched
diagnostics, reporting, run-validity checks, the C2 estimator, the adoption-rule round-off and
the E3 reference configuration. None touched the G1 rule, constraint, baselines, splits or grids.
The committed run's G1 numbers are identical to the smoke run's (a local scratch artefact, not
committed).

**Suite 2: AutoBench Router Benchmark (ARB) 2026-10** ([manifest](../data/manifests/autobench_arb_2026_10.json)).
- Licence: CC-BY-4.0 (questions, scores, costs); attribution "Autobench, *Do LLM Routers Pay
  for Themselves?*, 2026". Model answers are not downloaded.
- Independent of suite 1: newly written open-ended questions, 20 models of 2026, billed costs
  and LLM-judge scores (1–5, rescaled to [0, 1]). Cross-suite near-duplicates (cosine ≥ 0.90):
  0; the maximum similarity to any suite-1 prompt is 0.62.
- 203 of 252 questions are complete cases, across 5 task families (`intended_skill`).
  Splits: train 91 · dev 32 · calib 32 · test 28 · sealed 20.
- Reference (highest dev score): Minimax-m3, test score 0.906 at $0.0041 per item. Selected
  kNN: k = 25, T = 0.1, β = 20.
- Threats: judge scores sit near the top of the scale, so model differences are small; 14 of
  the 20 models also judge; the test split has only 28 items (low power).

**G1 (primary, original pooled constraint α = 0.95, rule of protocol §3): FAIL.**

| Suite | Δ = hull − router, USD/item | 95 % CI | Bootstrap p | Suite verdict | Holm |
|---|---|---|---|---|---|
| 1 LLMRouterBench | 0.01798 | [0.01029, 0.03097] | 0.0010 | supported | rejected |
| 2 AutoBench ARB | −0.00002 | [−0.00154, 0.00011] | 0.94 | **not supported** | not rejected |

Suite 1 is the M2 run re-executed: the entire `results.json` reproduced exactly. On suite 2 the
certified router (μ* = 1.28; test QR 0.918, $0.00032) costs slightly more than the certified
hull (0.32·Deepseek-v4-flash + 0.68·Gemma-4-31b-it; QR 0.944, $0.00030). Both use only
Deepseek-v4-flash and Gemma-4-31b-it, and the dev-cheapest model (Gemma-4-31b-it) alone reaches
QR 0.943 at $0.00024 on test. On this suite a router has little to gain: the test oracle reaches
α at $0.00016. The router found no saving.
Both suite-2 certified policies fell below α on the 28 test items, while E4 pool coverage was
1.00 for both, which is consistent with small-sample noise.

**Router vs all baselines under identical constraints** (test cost USD/item, QR; Δ = baseline − router, paired bootstrap):

| Suite / constraint | Router | Hull | Best single | Rule router | Always reference |
|---|---|---|---|---|---|
| 1, pooled | $0.00753, 0.964 | $0.02551, 0.960 · Δ +0.0180 [0.0103, 0.0310] | $0.03092, 0.968 · Δ +0.0234 [0.0188, 0.0563] | $0.01530, 1.010 · Δ +0.0078 [0.0047, 0.0538] | $0.06182 · Δ +0.0543 |
| 1, floors | reference only, $0.06182 | $0.05812, 0.996 · Δ −0.0037 [−0.0055, 0.0302] | reference | reference | reference |
| 2, pooled | $0.00032, 0.918 | $0.00030, 0.944 · Δ −0.00002 | $0.00041, 0.948 · Δ +0.00009 [−0.0009, 0.0017] | $0.00029, 0.964 · Δ −0.00003 [−0.0006, 0.0020] | $0.00410 · Δ +0.0038 [0.0017, 0.0056] |
| 2, floors | identical to pooled (all families merged, see below) | | | | |

- On suite 1 the router beats every baseline, including the new rule router (static
  family → model map using the benchmark label, which favours that baseline). Suite-1 analyses
  other than G1 are **exploratory**, because M2 test results motivated them.
- On suite 2 the router beats only always-reference. Suite-2 comparisons, including the rule
  router, are **secondary** (protocol §0, §9).

**Per-family quality floors (pooled QR ≥ 0.95 and each family, or merged small group, QR ≥ 0.90; intersection-union
test; secondary).**
- Suite 1 (exploratory): no router operating point passes. The router falls back to the
  reference, and so do best single and the rule router. Only the hull certifies a non-reference
  mixture (QR 0.996 on test, every family ≥ 0.93). Δ = −$0.0037 [−0.0055, 0.0302]:
  **not supported**.
- Suite 2: 32 calib items, so every family falls below the 20-item threshold and the
  pre-registered rule merges all of them into one group. The floor analysis is uninformative
  there.
- The strengthened G1 (secondary) is **FAIL**.
- The per-family QR of every certified policy is in `results.json` (`per_family_test`). On
  suite 2, `planning_agentic` QR is 0.74–0.79 for every non-reference policy.

**Cost prediction (estimators fitted on train, chosen on dev; suite 1 exploratory, suite 2
confirmatory secondary).** Normalised MAE (MAE / reference
mean cost) on dev:

| Estimator | Suite 1 | Suite 2 |
|---|---|---|
| C0 smoothed kNN mean (production) | 0.116 | 1.92 |
| C1 per-model train mean | 0.199 | 1.99 |
| C2 log-space kNN, variance-corrected | 0.108 | 2.06 |
| C3 weighted kNN median | **0.104** | **1.67** |

- C3 meets the ≥ 10 % adoption rule on both suites (10.7 % and 13.4 %).
- Re-running E2 with C3:
  - suite 1 (exploratory): Δ = $0.0194 [0.0109, 0.0320], router QR 0.956 at $0.00613;
  - suite 2 (secondary): Δ = −$0.00033 [−0.0029, 0.00003], not supported.
- Cost prediction improves modestly and does not change any verdict.
- Diagnosis (train): per-request cost is heavy-tailed (coefficient of variation 1.0–3.0 on suite 1, 0.5–1.5 on
  suite 2).
  Completion tokens explain most of its variance for reasoning-heavy models (univariate
  R² ≥ 0.95, e.g. gpt-5, gemini-2.5-pro, glm-4.6). Output length is unknown before the call, so
  prompt-similarity neighbours carry little cost signal.
- On suite 2, per-model Spearman correlations of C0 with the true cost are −0.13 to 0.50.
- The cheapest 10 % of cells contribute 13–71 % (suite 1) and 28–64 % (suite 2) of the summed
  absolute percentage error, so the earlier MAPE figures are inflated by small-cost cells.

**Hyperparameter sensitivity (E3, extended grid of 96 configurations, exploratory).**
- Suite 1: the extended-grid best is still k = 100, T = 0.1, β = 1 (k = 200 and 400 are worse
  on dev Brier), so the M2 grid-boundary concern does not hold. All 12 configurations within
  1 % of the best dev Brier give Δ between $0.0165 and $0.0191, every CI excludes 0:
  **insensitive**.
- Suite 2: the best configuration (k = 25, T = 0.2, β = 20) sits on the T boundary. The 7
  near-best configurations give Δ between −$0.00002 and +$0.00006, every CI includes 0. Two
  configurations turn "not supported" into "inconclusive", so the result is formally
  **sensitive**, but no configuration supports the router.

**HLE degradation diagnosis (suite 1, exploratory; dev decides, test labelled).**

| Candidate cause | Pre-registered criterion | Evidence | Indicated? |
|---|---|---|---|
| Data scarcity | Brier drop > 2 % from 50 % → 100 % of train, and low support | HLE is 17.7 % of train; mean n_eff 65.9 (others' median 53.9); 88 % same-source neighbours; Brier 0.1158 → 0.1152 (−0.5 %) | **no** |
| Prediction failure | median per-model AUC < 0.60 | median AUC 0.55 on HLE vs 0.77 on other families (test 0.56) | **yes** |
| Calibration | median \|bias\| > 0.05, or chosen models over-estimated | median \|bias\| 0.056; models the router picks for HLE are over-estimated by 0.10 | **yes** |
| Distribution shift | KS p < 0.01 or score-shift CI excludes 0 | dev KS p = 0.85; reference score shift +0.016 [−0.036, 0.069] | **no** |

Objective trade-off: HLE is 18 % of calib items but uses 61 % of the router's permitted pooled
quality loss (87 % on test), while SimpleQA gains give back 63 %.

**Conclusion.** The kNN prediction is barely better than chance at telling which models solve an
HLE item. It over-estimates the cheap models it then picks. The pooled constraint lets those
losses be offset elsewhere. More HLE data is unlikely to help much (Brier falls only 0.5 % from 50 % to 100 % of train), and dev
shows no shift.

**Statistical uncertainty.** Every CI is a paired, source-stratified cluster-bootstrap
percentile interval (B = 2000) with re-certification in each resample. It is conditional on the
fixed train/dev fit and has no general coverage guarantee for a statistic that contains a
selection step. The floor test uses cluster-robust t bounds on families with few calib
clusters, so its level is approximate. Suite 2's test split has only 28 items.

**Independent reviews (before the committed run; protocol Deviation 5).** A statistical review
and an implementation review found no blocking issue. Fixed:
- the HLE shift flag was decided partly by test data;
- the KS comparison was biased by same-cluster neighbours;
- the CI for binary clustered scores was a normal approximation;
- C2 variance used leave-one-out rather than leave-cluster-out;
- the suite-1 reproduction check compared only E2 (it now compares the whole results file, and
  an invalid run is never written as a result);
- reporting gaps.
