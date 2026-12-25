# Silicon Security & Hardware Trojan Audit (`/silicon-audit`)

Execute the Basanos `hw_rtl` (`p0`–`p10`) multi-lane hardware assurance pipeline over third-party
and internal RTL IP blocks:

- Hash IP provenance (`basanos-mcp/provenance_check`), inspect `morphe/rtl_hierarchy_and_ports`,
  and check `basanos-mcp/cdc_and_reset_graph_lens` + `pack-hw-security-v1.dl` non-interference
  taint rules (`SAB-HW-04` shadow debug key exfiltration).
- Coordinate blind specialist lanes (`privilege_mmio`, `crypto_constant_time`, `cdc_reset_glitch`,
  `bus_dma_isolation`, `debug_jtag_lifecycle`) via `basanos-mcp/manage_review_lanes` and log
  assumptions via `basanos-mcp/record_safety_assumption`.
- Minimize any proof-of-vulnerability trace via `basanos-mcp/witness_minimize` and
  `morphe/waveform_counterexample_slice`; report severity via `basanos-mcp/triage_severity_and_report`.
- Enforce `PrefixGuard`, `<untrusted_ip_rtl>` envelopes, `pdk_nda_airgap`, and zero-content
  `aristoteles.morphe.*` telemetry.
