# 90-second product demonstration

A screen recording of the console on the synthetic demo tenant ([DEPLOYMENT.md](DEPLOYMENT.md#the-demo-tenant)).
Sign in as the demo tenant admin, plus an operator for the last beat. Keep the "Synthetic data"
banner in frame: everything shown is mock traffic, not a benchmark.

| Time | Screen | Action | Narration |
|---|---|---|---|
| 0:00–0:10 | Overview | Land on the overview | "NEXUS is a self-hosted gateway in front of your LLM providers. This tenant's last two weeks: requests, cost, errors and budget headroom, all from its own ledger." |
| 0:10–0:25 | Playground | Route `support`, send the default prompt; the answer streams; click **Why this model** | "Applications call one OpenAI-compatible endpoint. This request went to a route, and the gateway picked the cheapest model the policy allows." |
| 0:25–0:40 | Decision (funnel) | Point at `demo/premium-us` stopping at *Tenant region* | "Every decision is recorded. Each candidate is a track; this one stopped at the tenant-region check, because this tenant keeps data in the EU. No retry or fallback can ever relax that." |
| 0:40–0:50 | Playground | Set classification to *restricted*, send again | "Mark the data restricted, and public-tier models drop out before anything leaves." |
| 0:50–1:05 | Routing policies → support | Choose v3 with its run, **Activate**: refused for regression | "Changing routing needs evidence. Version 3 was evaluated, regressed, and the gateway refuses to activate it. Versions 1 and 2 went live on passing runs, with the evidence attached." |
| 1:05–1:15 | Budgets and limits, then Reliability | Show the hard budget and the per-key limit; then the count of requests recovered by fallback | "Budgets are reserved before each attempt, so they cannot be overspent. A failing provider is routed around." |
| 1:15–1:25 | Shadow policies | Agreement 95 % CI and the predicted cost change | "A candidate policy can run in shadow, deciding beside the live route without serving anything." |
| 1:25–1:30 | Audit trail (operator) | **Verify** shows *Intact* | "And every change is in a tamper-evident audit chain. NEXUS: routing you can explain, prove and govern." |

Recording notes:
- Use the production containers (no development badge), 1440 × 900, light theme.
- Do not show `.demo/secrets.env` or the sign-in field with a credential in it.
- The reliability and shadow figures depend on the seed's random-free but time-dependent
  traffic. Read the numbers off the screen; do not quote figures from this script.
- Avoid claims the demo cannot support: no "saves X %", no production-scale performance.
