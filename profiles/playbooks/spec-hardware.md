# Hardware Specification & SystemRDL Compilation (`/spec-hardware`)

Compile datasheet and architecture requirements into a Tier 2/3 EARS hardware capsule (`spec.md`,
`registers.rdl`, `constraints.sdc`) with zero pin/voltage conflicts against `d008_datasheets_pdk`:

- Query `noesis/datasheet_pin_errata_crosswalk` for exact ADR-008 normative pin electrical limits,
  strapping rules, and errata spans with SHA-256 locators.
- Lower `registers.rdl` deterministically via `morphe/lower_systemrdl` into synthesizable RTL CSRs
  and Rust/C MMIO PAC headers, then check zero register-to-firmware drift via `logos/check_contract_drift`.
- Inspect module ports with `morphe/rtl_hierarchy_and_ports` and post the architecture delta card
  to Modulo Reviewer Inbox (`modulo/post_inbox_card`).
- Enforce `PrefixGuard`, `<untrusted_ip_rtl>` envelopes, `pdk_nda_airgap` custody controls, and
  zero-content `aristoteles.morphe.*` telemetry.
