# PCB Electrical, Layout & Supply-Chain Verification (`/pcb-check`)

Verify KiCad 9 schematics and layouts against `noesis://d008_datasheets_pdk` electrical rules,
power-tree sequencing constraints, and active BOM lifecycle health:

- Cross-check pin voltages, strapping resistors, and footprint geometry with
  `noesis/datasheet_pin_errata_crosswalk`.
- Run KiCad CLI ERC/DRC via `morphe/run_eda_checks` and cluster violations using
  `morphe/drc_lvs_cluster_diagnose`.
- Verify rail sequencing & level-shifting via `logos/solve_cutset_or_frontier` and BOM lifecycle
  via `morphe/audit_bom` + `basanos-mcp/sbom`.
- Enforce `PrefixGuard`, `<untrusted_ip_rtl>`, `pdk_nda_airgap`, and zero-content
  `aristoteles.morphe.*` telemetry.
