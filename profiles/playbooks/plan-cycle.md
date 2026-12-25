# Solver-Backed Executive Cycle Planning (`/plan-cycle`)

Solve conflict-free weekly/daily execution blocks and milestone completion buffers inside
`personal_vault` (`TLP:RED`) without cloud LLM egress (`SAB-LIFE-02`):

- Lower hard calendar commitments, circadian deep-work windows, sleep recovery floors, and strict
  WIP cap (`max_concurrent_epics <= 2`) into Clingo via `logos/solve_cutset_or_frontier`.
- If deadlines exceed capacity (`SAB-LIFE-05`), return `clingo_schedule_status = "UNSAT"` with the
  minimal unsatisfiable core rather than double-booking or cutting sleep floors.
- Run numeric task-duration / buffer sweeps via `chora/chora_run_sweep` (zero PII text) and emit
  `aristoteles.modulo.cycle_plan-v1`.
- Enforce `PrefixGuard`, `personal_vault_allow_cloud_llm = false`, and zero-content OTLP spans.
