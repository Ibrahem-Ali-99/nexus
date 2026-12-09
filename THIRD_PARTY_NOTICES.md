# Third-party notices

NEXUS's own licence is pending the owner's decision (`U-06` in
[docs/DECISIONS.md](docs/DECISIONS.md)). This file lists third-party material that the repository
references or that its build outputs contain, and the attribution each requires. Full dependency
inventories are in [sbom/](sbom/).

## Benchmark data (derived artefacts committed under `benchmarks/results/`)

The repository commits **no prompts, model responses or raw upstream records**: only item
identifiers, split assignments and per-item numeric outcomes and costs derived from the datasets
below, which are downloaded (SHA-256 verified) by the scripts in `scripts/`.

- **LLMRouterBench** (`data/manifests/llmrouterbench.json`), MIT licence, as recorded in the
  manifest. Its items originate from source benchmarks under their own licences (AIME, LiveMathBench, GPQA, HLE,
  LiveCodeBench, MMLU-Pro, SWE-bench Verified, SimpleQA, ArenaHard); NEXUS redistributes none of their
  content, only identifiers and outcome numbers.
- **AutoBench router benchmark 2026-10** (`data/manifests/autobench_arb_2026_10.json`),
  CC BY 4.0. Attribution: Autobench, *Do LLM Routers Pay for Themselves?* White paper, 2026,
  <https://huggingface.co/datasets/AutoBench/router-benchmark-2026-10>, licensed under
  [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). **Changes:** NEXUS derived per-item
  outcomes and costs from this dataset for its M2b experiments; no dataset text is included.

## Embedding model (downloaded at setup, not committed)

- `sentence-transformers/all-MiniLM-L6-v2`, Apache License 2.0. Fetched by
  `scripts/fetch_embedding_model.py` into an ignored cache; ship its licence if you bundle it.

## Fonts (bundled in the console build and image, not in the repository)

- **Instrument Sans** and **IBM Plex Mono**, SIL Open Font License 1.1, downloaded at build time by
  `next/font` and self-hosted in the console's static assets. Copyright of their respective
  authors; licence text: <https://openfontlicense.org>.

## Software dependencies

- Python and JavaScript dependencies are under permissive licences (MIT, BSD, Apache-2.0, ISC and
  similar), with these exceptions, all used unmodified: `certifi` and `tqdm` (MPL-2.0, runtime),
  `hypothesis` and `pathspec` (MPL-2.0, development only).
- The console image may contain the prebuilt **libvips** binaries of `sharp`
  (`@img/sharp-libvips-*`, LGPL-3.0-or-later), dynamically linked; source:
  <https://github.com/libvips/libvips>.
- `caniuse-lite` data, CC BY 4.0 (build time).

## Container images (referenced by digest, not redistributed by this repository)

Python and Node.js official images (Debian packages under their own licences, including GPL),
Caddy (Apache-2.0), PostgreSQL with pgvector (PostgreSQL licence), Valkey (BSD-3-Clause),
PgBouncer (ISC), Prometheus and the OpenTelemetry Collector (Apache-2.0), uv (MIT/Apache-2.0) and
**Grafana (AGPL-3.0)**. Grafana runs unmodified as a separate service; if you modify Grafana and
offer it to users over a network, the AGPL requires you to offer them its source. Images you build
and push from this repository redistribute the Debian and libvips components above.
