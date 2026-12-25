# Multi-Physics Thermal, PDN Droop & PVT Sweep (`/physics-sweep`)

Bridge Logos symbolic switching envelopes (`logos.envelope-v1`) to Chora `:8200` continuous
multi-physics sweeps (`aristoteles.chora.physics_template-v1`) behind `/run/oikos/locks/heavy_solver.flock`:

- Validate `chora-physics.template.json` via `chora/chora_validate_model`. If any thermal
  resistance (`theta_jc_c_per_w`, `theta_ca_c_per_w`), decap, inductance, or clock uncertainty
  constant is missing or null, halt immediately with `status = "needs-parameters"` (`SAB-HW-05`).
- Execute transient PDN droop and thermal RC sweeps via `chora/chora_run_sweep` and inspect any
  `chora.witness-v1` violation trajectory via `chora/chora_rewind_inspect`.
- Feed worst-case voltage/temperature derating back into `morphe/timing_critical_cone_slice`.
- Enforce `PrefixGuard`, `<untrusted_ip_rtl>`, `pdk_nda_airgap`, and zero-content
  `aristoteles.morphe.*` telemetry.
