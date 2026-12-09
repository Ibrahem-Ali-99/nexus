# Product evidence

`screenshots/` holds console screenshots of the redesigned console (docs/DESIGN_SYSTEM.md), captured on 2026-12-09 from the **production
containers** (`deploy/compose/platform.yml`) after a fresh install, through the HTTPS proxy, by
`console/tests/e2e/gallery.spec.ts`:

```sh
E2E_GALLERY=../docs/evidence/screenshots npx playwright test gallery.spec.ts   # plus the E2E_* variables
```

| Folder | Pages |
|---|---|
| `overview/` | Tenant overview (light, dark, mobile) |
| `playground/` | Streaming playground |
| `routing/` | Models, routing policies, a route with its activation evidence, shadow policies |
| `decisions/` | Decision list, the constraint funnel |
| `spend/` | Usage and cost, budgets and limits |
| `operate/` | Reliability, platform health |
| `evaluate/` | Experiments and a run |
| `govern/` | Tenant and projects, tenants, access, audit trail |
| `access-control/` | Sign-in, a viewer's read-only route page, a tenant admin refused on another tenant |
| `states/` | Empty and not-found states |

Every tenant page shows **synthetic** data: the `demo-synthetic` tenant, served by the mock
provider, seeded by `scripts/seed_demo.py` and given a labelled generated history by
`scripts/seed_history.py`. None of it is a MEASURED result. Each image was
checked: no credential, key or secret is visible. Keys and credentials appear only as stored
prefixes, and the configuration page shows secrets only as "configured".

`before-after/` pairs the pre-redesign gallery (commit 0d998bd) with the current one for the
main pages, rendered by `console/scripts/before-after.mjs`.

Commit identifiers were rewritten once, before publication, to replace the author e-mail with a
GitHub noreply address; files are unchanged. Artefacts record the original identifiers:
[COMMIT_MAP.md](COMMIT_MAP.md) maps each to its published commit.
