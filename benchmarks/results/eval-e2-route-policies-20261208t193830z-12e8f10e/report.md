# Experiment `e2-route-policies`

MEASURED offline on the named dataset; not a production routing result. Run `eval-e2-route-policies-20261208t193830z-12e8f10e`, git `12e8f10e879b`, dataset `llmrouterbench@bench-release-s3000-seed0` (fingerprint `ec14648ed2fa`), seed 20261208, 2000 paired bootstrap resamples, 95% intervals.

| arm | kind | quality (CI) | pass rate | cost USD | error rate | p95 ms |
|---|---|---|---|---|---|---|
| static-gpt-5 | route | 0.5868 (0.5728-0.6010) | 0.592 | 85.3487 | 0.000 | n/a |
| cheapest-3 | route | 0.4242 (0.4095-0.4387) | 0.433 | 2.2572 | 0.000 | n/a |
| rule-long-to-gpt-5 | route | 0.4362 (0.4213-0.4500) | 0.443 | 30.2334 | 0.000 | n/a |

Paired against baseline `static-gpt-5`:

| arm | quality delta (CI) | p | cost ratio (CI) | verdict |
|---|---|---|---|---|
| cheapest-3 | -0.1627 (-0.1820 to -0.1438) | 0.001 | 0.026 (0.025-0.028) | **regression** (quality: regression, cost: pass) |
| rule-long-to-gpt-5 | -0.1507 (-0.1708 to -0.1315) | 0.001 | 0.354 (0.325-0.386) | **regression** (quality: regression, cost: pass) |

Regression detected: **yes**.
