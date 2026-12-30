---
type: Operations
title: "Metrics, cost and ceilings"
description: "Spending limits, Prometheus and OTLP metrics, per-turn telemetry, traces, and the offline ranking of models."
tags: [metrics, cost, limits, telemetry, tracing]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:35:58.704Z
sources:
  - id: openwiki-source-5d3eb2022bb994e6df714457
    resource: repo://src/praxis_harness/executor.py
  - id: openwiki-source-ce93617801b55616e506d5b0
    resource: repo://src/praxis_harness/limits.py
  - id: openwiki-source-8aa3c2fecfbb06270123adf1
    resource: repo://src/praxis_harness/metrics.py
  - id: openwiki-source-431859361358d3c495b8011c
    resource: repo://src/praxis_harness/routing.py
  - id: openwiki-source-fc0845a65bce7c3466915e5e
    resource: repo://src/praxis_harness/telemetry.py
generated: { by: "claude-code", at: "2026-12-23T21:35:58.704Z" }
---

# Metrics, cost and ceilings

## Ceilings

Four limits can stop a run:

| Limit | Meaning |
| --- | --- |
| `input_tokens` | All input tokens, cached ones included |
| `output_tokens` | All tokens the model writes |
| `cost_usd` | Spending at the configured prices |
| `wall_seconds` | Working time of the run, without pauses |
| `unproductive_turns` | Turns in a row in which every call failed, or that repeated the last turn |

They can be set in the worker configuration, in a profile and in the process (`metadata.harness.limits`). The smallest value of each wins, so no source can raise another's limit. Unknown names and values that are not positive are `invalid_limits`.

Spending is added up from the [ledger](../state/checkpoints-and-ledger.md), so ceilings hold across pauses and crashes. A run that reaches one ends as `partial` with `harness_budget_exhausted` and the name of the limit in `stderr`. How closely a limit holds differs:

- `input_tokens` looks ahead. The run stops when another request as large as the last one would exceed the limit.
- `output_tokens` and `cost_usd` are checked after the fact, so the last turn can go over them.
- `wall_seconds` is also a timer and cuts into a running turn.

The playbooks here limit tokens and not dollars, so they need no prices.

Prices are in `[prices."<provider>/<model>"]`, in USD per million tokens, with separate values for cache reads and writes. A cost ceiling without a price for the model is refused before the run starts. Without a ceiling, a missing price counts as zero, and the reported cost is then too low.

These ceilings are the harness's own. The kernel's budgets are separate and are fed by the usage events of each turn.

## Metrics

`GET /metrics` on the worker's listener is Prometheus text. The important series are:

- `techne_prompt_cache_hit_ratio`: a fall usually means that the [prompt prefix](../context/prompt-and-providers.md) is no longer stable between runs, or that requests are too far apart for the provider's cache;
- `techne_cost_usd_per_verified_commit`: all spending divided by approved runs, so failed runs count as well;
- `techne_spill_bytes_saved_total`: tool output kept out of prompts;
- `techne_runs_open` and `techne_draining`: the state of a shutdown.

A process's approval is counted once, however often the verdict is reported.

With `OTEL_EXPORTER_OTLP_ENDPOINT` set, the same values are also pushed every 30 seconds and once at the end. Prefer that where workers are short-lived. A failing collector is logged once and never disturbs a run. Counters live in memory and start at zero in a new worker.

## Telemetry per turn

Each turn is reported to the kernel as a `worker.usage` event with tokens, tool calls, `cost_microusd` and cache counters. The same record, with playbook hashes, is appended to `.praxis/telemetry/<attempt>.jsonl` in the workspace. The kernel does not publish that directory with the result.

## Comparing models offline

`techne eval` reads these files and ranks models, or pairs of model and playbooks with `--by pair`. It orders by approval rate, then mean cost, then cache-hit ratio. No model is called. Pass the kernel's decisions with `--verdicts`: a run without a verdict counts as not approved, so a ranking without verdicts says little about quality.

## Traces

A dispatch continues the kernel's W3C trace, with spans for the dispatch and for every model and MCP request. MCP servers receive the `traceparent` header and model providers do not. Commands in the sandbox are not traced.

Tests: `tests/test_ledger.py` for ceilings, `tests/test_cancel_and_metrics.py`, `tests/test_verdict.py`, `tests/test_tracing.py` and `tests/test_playbooks_routing.py`.
