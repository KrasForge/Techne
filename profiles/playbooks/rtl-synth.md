# RTL Synthesis, Lint & CDC Verification (`/rtl-synth`)

Synthesize and lint HDL modules in hermetic `net_none` worktrees without dumping raw OpenSTA tables:

- Inspect module boundaries with `morphe/rtl_hierarchy_and_ports` (sub-2 KiB `skeleton.rtl.json`).
- Run `morphe/run_rtl_synth` and inspect only the top-K critical paths via
  `morphe/timing_critical_cone_slice`.
- Run `basanos-mcp/cdc_and_reset_graph_lens` and Logos Soufflé CDC rules (`SAB-HW-02`): reject any
  unsynchronized multi-bit CDC crossing or combinational glitch on async resets.
- Enforce `PrefixGuard`, `<untrusted_ip_rtl>` envelopes, `pdk_nda_airgap` custody, and zero-content
  `aristoteles.morphe.{stage,slack_ns,cell_count,solver_runtime_ms,custody_mode}` telemetry.
