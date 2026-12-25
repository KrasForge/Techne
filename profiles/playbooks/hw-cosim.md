# Deterministic HW/SW Co-Simulation & Fault Injection (`/hw-cosim`)

Co-simulate compiled Verilator C++ RTL models alongside Domain II Rust/C firmware under Laplace
deterministic bus-delay, IRQ jitter, DMA reordering, and SEU bit-flip fault schedules:

- Verify zero SystemRDL-to-firmware MMIO header drift via `logos/check_contract_drift` (`SAB-HW-03`).
- Drive deterministic fault schedules via `laplace/run_dst_scenario` and export replay receipts via
  `laplace/export_replay_receipt`.
- Slice failing co-sim traces with `morphe/waveform_counterexample_slice` and score diff-scoped HDL
  mutation kill-rates via `basanos-mcp/run_dynamic_and_oracles`.
- Enforce `PrefixGuard`, `<untrusted_ip_rtl>`, `pdk_nda_airgap`, and zero-content
  `aristoteles.morphe.*` telemetry.
