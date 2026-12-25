# Read-Only Host & Solver Contention Triage (`/ops-triage`)

Diagnose swap-disabled compact host memory pressure, PSI stalls, `heavy_solver.flock` queuing, or
degraded local daemons without mutating host state:

- Read `oikos/oikos_slice_pressure_lens` and `oikos/otlp_trajectory_anomaly_slice` (both sub-2 KiB).
- Inspect crash bundles or syscall anomalies via `laplace/inspect_backtrace` and
  `laplace/summarize_syscalls`.
- Never restart services or edit cgroup slices directly; propose any remediation as an approval
  card in Modulo Reviewer Inbox (`modulo/post_inbox_card`).
- Enforce `PrefixGuard` and zero-content `aristoteles.oikos.*` spans (`SAB-OPS-04`).
