# Experiment `e1-model-comparison`

MEASURED offline on the named dataset; not a production routing result. Run `eval-e1-model-comparison-20261208t193821z-12e8f10e`, git `12e8f10e879b`, dataset `llmrouterbench@bench-release-s3000-seed0` (fingerprint `ec14648ed2fa`), seed 20261208, 2000 paired bootstrap resamples, 95% intervals.

| arm | kind | quality (CI) | pass rate | cost USD | error rate | p95 ms |
|---|---|---|---|---|---|---|
| gpt-5 | model | 0.5868 (0.5728-0.6010) | 0.592 | 85.3487 | 0.000 | n/a |
| gemini-2.5-pro | model | 0.6027 (0.5880-0.6187) | 0.610 | 178.0319 | 0.000 | n/a |
| gemini-2.5-flash | model | 0.4353 (0.4207-0.4495) | 0.443 | 24.5796 | 0.000 | n/a |
| deepseek-v3-0324 | model | 0.4242 (0.4095-0.4387) | 0.433 | 2.2572 | 0.000 | n/a |
| qwen3-235b-a22b-2507 | model | 0.5463 (0.5313-0.5608) | 0.553 | 2.5556 | 0.000 | n/a |

Paired against baseline `gpt-5`:

| arm | quality delta (CI) | p | cost ratio (CI) | verdict |
|---|---|---|---|---|
| gemini-2.5-pro | 0.0158 (-0.0048 to 0.0361) | 0.056 | 2.086 (1.950-2.230) | **regression** (quality: pass, cost: regression) |
| gemini-2.5-flash | -0.1515 (-0.1730 to -0.1294) | 0.001 | 0.288 (0.257-0.323) | **regression** (quality: regression, cost: pass) |
| deepseek-v3-0324 | -0.1627 (-0.1842 to -0.1414) | 0.001 | 0.026 (0.025-0.029) | **regression** (quality: regression, cost: pass) |
| qwen3-235b-a22b-2507 | -0.0405 (-0.0640 to -0.0192) | 0.001 | 0.030 (0.028-0.033) | **inconclusive** (quality: inconclusive, cost: pass) |

Regression detected: **yes**.
