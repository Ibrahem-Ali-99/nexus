# NEXUS

Self-hostable LLM gateway whose core is a constraint-aware, evaluation-driven model router.
Start with [docs/PROJECT_VISION.md](docs/PROJECT_VISION.md); project rules are in [CLAUDE.md](CLAUDE.md).

**Status:** M0 (foundation) and M2 (offline routing lab) only. There is no gateway yet.
Every number in this repository is labelled **TARGET** or **MEASURED**; measured numbers link to
an artefact under [benchmarks/results/](benchmarks/results/).

## Requirements

- [uv](https://docs.astral.sh/uv/) ≥ 0.9 (installs the pinned Python 3.12 automatically)
- Docker with Compose v2 (only for the local infrastructure stack)
- Windows: Git Bash or WSL2 for the shell snippets below; PowerShell works for `uv` commands

## Development

```sh
uv sync --locked                 # create .venv from the hash-pinned lockfile
uv run python scripts/check.py   # format, lint, types, import contracts, tests, dependency audit
```

Local infrastructure (Postgres + pgvector, Redis, OTel Collector, Prometheus, Grafana;
not used by M2):

```sh
cp .env.example .env             # then replace every CHANGE_ME
docker compose --env-file .env -f deploy/compose/docker-compose.yml up -d --wait
```

## Offline routing lab (M2)

See [benchmarks/README.md](benchmarks/README.md) for dataset provenance, how to fetch data with
verified checksums, and how to reproduce each experiment.

## Layout

| Path | Contents |
|---|---|
| `src/nexus/routing/` | I/O-free routing library shared by the gateway (later) and the lab |
| `src/nexus/evaluation/` | Datasets, splits, baselines, metrics, calibration experiments, reports |
| `src/nexus/embedding/` | Local ONNX sentence embeddings (pinned model files, no runtime download) |
| `tests/` | Unit, property-based and data tests |
| `scripts/` | Developer tooling (`check.py`, data fetching) |
| `deploy/compose/` | Local infrastructure stack (digest-pinned images) |
| `data/manifests/` | Committed provenance and checksums of external data; raw data is git-ignored |
| `benchmarks/results/` | Committed experiment artefacts (MEASURED results) |
