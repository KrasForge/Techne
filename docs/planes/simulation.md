---
type: Plane
title: "Simulation: deterministic experiments"
description: "Pinned experiments, sweeps with convergence rules, units and uncertainty, and figures that trace back to their run."
tags: [simulation, reproducibility, sweeps, figures]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:35:58.704Z
sources:
  - id: openwiki-source-f5c4a2d980858d3e86e7d8a9
    resource: repo://src/techne/sim/child.py
  - id: openwiki-source-006dcc2e5ccd8e668deec513
    resource: repo://src/techne/sim/figures.py
  - id: openwiki-source-a13dfd626445e48b455dc971
    resource: repo://src/techne/sim/kernel.py
  - id: openwiki-source-e8a01718e21ba7ef33e01056
    resource: repo://src/techne/sim/manifest.py
  - id: openwiki-source-09dba883c644b500909b93c5
    resource: repo://src/techne/sim/sweep.py
generated: { by: "claude-code", at: "2026-12-23T21:35:58.704Z" }
---

# Simulation: deterministic experiments

The simulation plane makes numbers repeatable. The same pinned inputs give the same bytes, and a published figure can be traced back to the run that produced it.

## One experiment

An `experiment.v1` manifest pins the model code, the parameter grid, the random generator and its root seed, the dependency lockfile and all inputs by digest. The `run_id` is derived from all of this, so a changed input is a different run.

`techne sim run` checks each pin again and starts the model in a fresh, isolated Python interpreter. There an audit hook refuses clocks, unseeded randomness, writes, sockets, subprocesses and files that were not declared, with `nondeterministic_experiment_input`. The hook is a guard against accidents in your own model code. It is not a sandbox for hostile code; for that see [Sandbox and secrets](../security/sandbox-and-secrets.md).

The result is a `run-bundle.v1` that is written once. Running again must reproduce it byte for byte.

## Sweeps

A `sweep.v1` compares a baseline with interventions over a sampled parameter space. Every sample uses the same random numbers for the baseline and for each intervention. Differences between them therefore come from the intervention and not from luck, and fewer samples are needed.

Work is split into chunks that run in parallel child interpreters, with limits for memory and time. Finished chunks are stored, so an aborted sweep keeps them. Convergence is checked only at chunk boundaries, which makes the stopping point reproducible.

A sweep that uses up its budget first, or that was completed from the chunks of an aborted run with `--finalize`, is marked `partial_convergence`. `techne sim sweep` then exits with a status other than 0, and the result cannot be used in a release.

## Data, units, uncertainty

- **Vintages:** a statistical series is fetched as it was known on a date (`as_of`) and frozen. Mixing dates, or a release that was changed afterwards, gives `vintage_drift_detected`.
- **Units:** each currency is a dimension of its own, and percent and ratio are different. Adding values that do not fit is `unit_mismatch`.
- **Uncertainty:** an `Uncertain` value carries its interval through sums and products. Converting it to a plain float raises `uncertainty_dropped`, so the interval cannot get lost by accident. The propagation treats the inputs as independent.

## Figures

A figure is an SVG with a `figure-bundle.v1` beside it. The bundle holds the data rows, the scales, the run and the input vintages. `trace_figure` reads the position of each mark back through the scales, and compares it with the data and the run bundle. A figure that was edited by hand fails with `unverified_derived_figure`. [Compose](compose.md) applies this check to every `derived_figure` in a release.

`python -m techne.sim.mcp` offers the same steps to agents: `define_experiment`, `run_sweep`, `compare_interventions` and `export_figure`.

Tests: `tests/test_sim_kernel.py`, `test_sim_series.py`, `test_sim_sweep.py` and `test_sim_figures.py`.
