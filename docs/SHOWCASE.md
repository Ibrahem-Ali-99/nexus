# Static console showcase (GitHub Pages)

A free, static copy of the NEXUS management console for a portfolio: the real interface,
navigation, charts, theme switching and routing visualizations, over recorded synthetic data.
It has **no backend**. Every page says so, and every action is visibly simulated.

Status: **built and verified locally; not published.** Publishing needs the owner to enable
GitHub Pages and run the `showcase-pages` workflow.

## What it is and is not

| Shown | How |
|---|---|
| Overview, usage, budgets, reliability, models, routes, decisions (with the constraint funnel), shadow policies, access, audit trail, tenant, evaluations, platform | The production pages and components, rendered at build time from a snapshot of the synthetic `demo-synthetic` tenant |
| Theme switching (system, light, dark) | The production switch; stored in the browser |
| Navigation between pages | The production client router, with pre-rendered payloads |
| Actions (activate a route, set a budget, revoke a key, …) | The production forms; submitting shows "Simulated: … nothing was changed" |
| Playground | The production form; the response is generated in the browser and labelled `[Simulated response]`, served by `… (simulated)` |

It is **not** a live system:
- **Static data:** the data is a snapshot (date shown in the banner).
- **No filters:** query-string filters (date range, decision filters, paging) show their defaults.
- **No real behaviour:** nothing is routed, rate-limited, billed or audited.
- **No custom headers:** GitHub Pages cannot send them, so the showcase has no per-request
  Content Security Policy. It has no secrets and no backend to protect.

## How it is built

The production console in `console/src/` is not modified. `npm run build:showcase` runs
`console/showcase/build.mjs`, which:

1. copies the console into `console/.showcase/` (git-ignored);
2. removes the parts that need a server: the request proxy and the playground route handler;
3. swaps in `console/showcase/overrides/`: simulated actions, an entry page instead of sign-in,
   the showcase banner with the simulated playground, and lists of pages to pre-render;
4. applies a few text transforms. Each must match exactly once, so a console change that breaks
   one fails the build (CI runs it on every pull request):
   - a fixed operator view of the synthetic tenant instead of a session cookie;
   - build-time cached reads;
   - the theme from the browser;
   - no sign-out;
   - default query parameters;
5. runs `next build` with `output: "export"` and the base path `/<repository>`. A build-time
   preload (`console/showcase/runtime.cjs`) answers the console's admin API reads from
   `console/showcase/fixtures/snapshot.json` and freezes the clock at the snapshot time, so the
   date windows match the data.

The result is about 36 MB with 223 pages, well within GitHub Pages' limits.

## Refreshing the snapshot

The snapshot comes from the local public-demo rehearsal stack (seeded with
`scripts/seed_demo.py --public-demo`). With that stack running:

```sh
cd console && node showcase/build.mjs --record   # records through docker exec into the gateway
node showcase/build.mjs                          # replay build, as CI does
```

How recording handles data:
- It reads only `GET` responses.
- It keeps only the synthetic tenant.
- Secret-shaped fields are replaced, although the admin API already reports secrets only as
  `"configured"`.
- The operator token stays inside the gateway container.

Review `snapshot.json` before committing it.

## Publishing (needs the owner's approval)

1. In the repository settings, Pages, set the source to "GitHub Actions".
2. Run the `showcase-pages` workflow by hand (Actions tab). It has no push trigger.

The site is then at `https://<owner>.github.io/<repository>/`. GitHub Pages is free for public
repositories: no card, no domain and no subscription.
