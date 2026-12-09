# Case study (draft): building a model router that is allowed to say no

*Draft for a technical write-up. Every number links to a committed artefact; nothing here is a
production result.*

## The problem

Teams that use several LLM providers want one endpoint, lower cost and better reliability. The
common answer is a gateway that "routes intelligently". In regulated or multi-tenant settings,
though, the hard part is not choosing the cheapest model. It is **never choosing a model the
request is not allowed to use**: one hosted in the wrong region, below the data's privacy
tier, outside a tenant's allow-list, too small for the prompt, or past a hard budget. That has
to hold under retries, fallbacks, caching and concurrency. And when a routing change is
proposed, someone has to show it does not make answers worse.

NEXUS set out to build that gateway, and to measure honestly whether learned routing earns its
place.

## Approach

**1. One constraint filter, applied everywhere.** Routing is split into a pure, I/O-free filter
and ranking library (`nexus.routing`) and the I/O around it. The filter runs for every attempt:
the first choice, each fallback and retry, shadow decisions and cache hits. The same filter
guards every egress path that carries tenant content. Property-based tests (Hypothesis, over
random registries, requirements and policies) check that a chosen model always satisfies every
hard constraint. They restate the constraints independently of the filter, and check that
selection fails closed when nothing is eligible (ADR-013).

**2. Decisions you can replay.** Each request stores a content-free decision record: every
candidate, the first constraint that excluded it, the ranking and every attempt. Because the
library is pure, a stored snapshot can be replayed offline to re-derive the identical decision.
A parity test enforces this. The console turns a record into a "constraint funnel": each
candidate is a track that stops at the check it failed.

**3. Changes gated on evidence.** A route version can go live only with a registered evaluation
run that is clean-tree, recent, bound by fingerprint to that exact version, and not regressing
against the live one (ADR-025). The gate is enforced in the admin API, not in the UI. Shadow
policies let a candidate decide beside the live route on a sample of traffic without serving
it. They report agreement with a confidence interval, and a cost change that is labelled
PREDICTED.

**4. Money as a hard constraint.** Each attempt reserves its worst-case cost before it is sent
and settles afterwards, so concurrent requests cannot overspend a hard budget.

## What we measured

- **Learned routing did not pass its own gate.** On one public suite a certified kNN router cost
  $0.0180/item less than the best non-routing mix at α = 0.95 (95 % CI [$0.0103, $0.0310]). On
  an independent second suite the saving vanished: Δ = −$0.00002/item, 95 % CI [−$0.00154,
  $0.00011]. The pre-registered rule therefore gives **G1: FAIL**, and learned routing stays
  disabled ([m2](../benchmarks/results/m2-impute_median-20261207T165811Z-ce57f907/),
  [m2b](../benchmarks/results/m2b-20261207T184749Z-a6f77ec3/)). Pooled quality also hid large
  per-benchmark losses, which is why per-family floors are part of the method.
- **The regression gate catches the obvious trap.** On recorded data, a "cheapest of three"
  route cost 2.6 % of the strongest single model but lost 0.163 quality (95 % CI −0.182 to
  −0.144). The gate marks it a regression and refuses activation
  ([e2](../benchmarks/results/eval-e2-route-policies-20261208t193830z-12e8f10e/report.md)).
- **The gateway is cheap to put in the path.** On one development host with a mock upstream it
  added p50 1.38 ms to small requests and sustained 711 RPS at concurrency 64 with no errors
  ([m1](../benchmarks/results/m1-overhead-20261208T092337Z-b528b6b0/)). Rewriting the streaming
  relay cut large-stream overhead from 10.24 to 1.84 ms p50
  ([after](../benchmarks/results/m1h-streaming-20261208T123434Z-9dea5275/)). With budgets and
  limits on, p50 rose to 6.83 ms, **missing** the 5 ms target
  ([m4](../benchmarks/results/m4-overhead-20261208T143356Z-7df083c9/)).
- **Reliability under fault.** 200/200 requests were served during an injected provider outage,
  and a 60-request race against a hard budget stayed within it
  ([fault injection](../benchmarks/results/m4-fault-injection-20261208T141034Z/)).

## Lessons

1. **Pre-register the decision rule.** Writing down G1 before the second suite made the
   negative result unambiguous, and kept a promising first suite from becoming a headline.
2. **Make the safe path the only path.** Putting the filter in a pure library shared by every
   path did more for correctness than any amount of review of individual call sites.
3. **Explainability is a data-model decision.** Storing the first failed constraint per
   candidate cost little and made the most persuasive screen in the console possible.
4. **Label everything.** Every figure in the repository is TARGET, MEASURED or PREDICTED, and
   the demo tenant is visibly synthetic. That discipline is cheap and builds trust.

## Limitations and next steps

- Not production-certified. No OIDC/MFA, a single-host deployment, and no off-host backups.
- Performance was measured on one Windows development host with a mock upstream.
- Learned routing remains disabled. A future attempt needs fresh suites and a new pre-registered gate.
- Next: identity-provider sign-in for the console, multi-replica measurements, and anchoring the
  audit chain externally.
