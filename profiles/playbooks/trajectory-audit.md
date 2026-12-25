# ADR-0014 Zero-Content Trajectory & Scorecard Audit (`/trajectory-audit`)

Audit `traces.parquet` and `scorecard.json` without reading raw prompts, completions, or file paths:

- Query `oikos/otlp_trajectory_anomaly_slice` for `PrefixGuard` cache-hit drops (< 0.85), > 2 KiB
  tool-spill loops, duplicate failing calls, and `aristoteles.oikos.otlp_schema_violation_count`
  (`SAB-OPS-04`).
- Cross-reference `heavy_solver.flock` wait spikes via `oikos/oikos_slice_pressure_lens` and stage
  regression root causes to Modulo Scorecard View (`modulo/stage_draft`).
- Enforce `PrefixGuard` and `enforce_zero_content_spans = true`.
