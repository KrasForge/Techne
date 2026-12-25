# Reproducible FPGA Bitstream Build & Sign-Off (`/fpga-bitstream`)

Build deterministic FPGA bitstreams (Yosys + nextpnr or hermetic vendor batch flow) inside fenced
Oikos runners and stage provenance-signed capsules for Modulo Reviewer Inbox approval:

- Verify module ports with `morphe/rtl_hierarchy_and_ports` and build via `morphe/run_fpga_bitstream`.
- Confirm clean timing (`f_max` > target + margin) via `morphe/timing_critical_cone_slice` and
  resource utilization within LUT/BRAM/DSP budget.
- Check host slice pressure with `oikos/oikos_slice_pressure_lens`, hash provenance via
  `basanos-mcp/provenance_check`, and post the release card via `modulo/post_inbox_card`.
- Enforce `PrefixGuard`, `<untrusted_ip_rtl>`, `pdk_nda_airgap`, and zero-content
  `aristoteles.morphe.*` telemetry.
