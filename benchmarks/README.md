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
uv run python scripts/fetch_llmrouterbench.py      # ~1.3 GB, SHA-256 verified, then extracted
uv run python scripts/fetch_embedding_model.py     # all-MiniLM-L6-v2 ONNX, SHA-256 verified
uv run python -m nexus.evaluation.m2               # refuses to run on a dirty working tree
```

Sensitivity analysis (exploratory): `uv run python -m nexus.evaluation.m2 --cost-policy as_recorded`.

The first run embeds all 12,166 prompts on CPU (about 1–2 minutes) and caches them under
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
