# Physical Place-and-Route, STA & DRC/LVS Closure (`/phys-place-route`)

Execute OpenROAD floorplan, placement, CTS, routing, SPEF extraction, OpenSTA multi-corner timing,
and KLayout/Magic/Netgen sign-off behind `/run/oikos/locks/heavy_solver.flock`:

- Inspect critical paths solely via `morphe/timing_critical_cone_slice` (never dump raw STA tables).
- Deduplicate geometric rule failures with `morphe/drc_lvs_cluster_diagnose`.
- Require setup/hold WNS >= 0 across corners, zero DRC/LVS/antenna violations, and reproducible
  GDSII SHA-256 before posting sign-off cards to Modulo Inbox.
- Enforce `PrefixGuard`, `<untrusted_ip_rtl>`, `pdk_nda_airgap` (`SAB-HW-06`), and zero-content
  `aristoteles.morphe.{stage,slack_ns,cell_count,drc_count,lvs_count,solver_runtime_ms,custody_mode}`.
