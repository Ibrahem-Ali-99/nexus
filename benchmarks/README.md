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

Verdict for this suite: **supported**. G1 cannot be decided yet, because it requires at least two independent suites and the second suite is deferred.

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

ROUTING_ENGINE_DESIGN §5 handles this with per-family floors, which M2 did not implement. Under a per-family constraint this result could change.

**Limitations.**
- One suite only, with the models and prices recorded upstream (transfer gap to current models).
- Inference is conditional on the fixed train/dev fit.
- The percentile bootstrap of a statistic with a selection step inside has no general coverage guarantee.
- k sits at the edge of its pre-registered grid; E3 (sensitivity) is deferred.
- The cost predictor is weak.
- The item-pooled average is dominated by SimpleQA and MMLU-Pro.
- Some sources are very small (AIME 9, LiveMathBench 18 test items).
