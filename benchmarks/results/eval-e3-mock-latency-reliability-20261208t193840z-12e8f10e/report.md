# Experiment `e3-mock-latency-reliability`

MEASURED offline on the named dataset; not a production routing result. Run `eval-e3-mock-latency-reliability-20261208t193840z-12e8f10e`, git `12e8f10e879b`, dataset `mock-smoke@v1` (fingerprint `baa116bf234e`), seed 20261208, 1000 paired bootstrap resamples, 95% intervals.

| arm | kind | quality (CI) | pass rate | cost USD | error rate | p95 ms |
|---|---|---|---|---|---|---|
| reference | model | 1.0000 (1.0000-1.0000) | 1.000 | 0.0014 | 0.000 | 3.0 |
| slow | model | 1.0000 (1.0000-1.0000) | 1.000 | 0.0014 | 0.000 | 47.5 |
| truncated | model | 0.0000 (0.0000-0.0000) | 0.000 | 0.0005 | 0.000 | 3.1 |
| unavailable | model | 0.0000 (0.0000-0.0000) | 0.000 | 0.0000 | 1.000 | 2.5 |

Paired against baseline `reference`:

| arm | quality delta (CI) | p | cost ratio (CI) | verdict |
|---|---|---|---|---|
| slow | 0.0000 (0.0000 to 0.0000) | 1.000 | 1.000 (1.000-1.000) | **regression** (quality: pass, error_rate: inconclusive, p95_latency: regression) |
| truncated | -1.0000 (-1.0000 to -1.0000) | 0.002 | 0.385 (0.385-0.385) | **regression** (quality: regression, error_rate: inconclusive, p95_latency: pass) |
| unavailable | -1.0000 (-1.0000 to -1.0000) | 0.002 | 0.000 (0.000-0.000) | **regression** (quality: regression, error_rate: regression, p95_latency: pass) |

Regression detected: **yes**.
