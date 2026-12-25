# Formal RTL Verification & LEC (`/formal-rtl`)

Prove discrete cycle-accurate safety, protocol liveness, datapath math, and RTL-to-gate Logical
Equivalence Checking (LEC) behind `/run/oikos/locks/heavy_solver.flock`:

- Run SymbiYosys/Z3/Bitwuzla, TLA+, and Lean 4 proofs (`logos/run_z3_check`, `logos/run_model_check`,
  `logos/run_lean_proof`) with mandatory `cover` vacuity gates (`SAB-HW-01`).
- Slice failing BMC/inductive witnesses strictly to the backward cone of influence using
  `morphe/waveform_counterexample_slice` (never dump raw `.fst`/`.vcd` waveforms).
- Verify CDC/reset structural safety via `basanos-mcp/cdc_and_reset_graph_lens`.
- Enforce `PrefixGuard`, `<untrusted_ip_rtl>`, `pdk_nda_airgap`, and zero-content
  `aristoteles.morphe.*` telemetry.
