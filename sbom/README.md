# Software bills of materials

Generated from the lockfiles on 2026-12-09 (F2). Regenerate after any dependency change:

```bash
uv export --locked --format cyclonedx1.5 --no-dev -o sbom/python-runtime.cdx.json
uv export --locked --format cyclonedx1.5 -o sbom/python-all.cdx.json
cd console
npm sbom --sbom-format cyclonedx --omit dev > ../sbom/console-runtime.cdx.json
npm sbom --sbom-format spdx --omit dev > ../sbom/console-runtime.spdx.json
```

| File | Format | Scope |
|---|---|---|
| `python-runtime.cdx.json` | CycloneDX 1.5 | gateway runtime dependencies |
| `python-all.cdx.json` | CycloneDX 1.5 | runtime and development dependencies |
| `console-runtime.cdx.json` | CycloneDX | console production dependencies |
| `console-runtime.spdx.json` | SPDX 2.3 | console production dependencies |

Container images are not covered; generate their SBOMs with an image scanner when building
release images.
