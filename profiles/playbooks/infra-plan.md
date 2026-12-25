# Sovereign Infrastructure Plan (`/infra-plan`)

Compile NixOS, systemd slice, Bubblewrap, nftables, or PostgreSQL RLS changes into a verified
`aristoteles.oikos.host_manifest-v1` rollout capsule before human sign-off:

- Compute capability, mount, port, and custody-tier deltas via `basanos-mcp/policy_reachability_diff`
  and verify `net_none` / air-gap non-interference via `logos/run_z3_check` & `logos/verify_datalog_equivalence`.
- Confirm 4-slice cgroup v2 memory ceilings fit physical RAM (`oikos/oikos_slice_pressure_lens`)
  on swap-disabled compact hosts (`SAB-OPS-01`) and stage the approval card via `modulo/post_inbox_card`.
- Enforce `PrefixGuard`, `require_ed25519_inbox_receipts = true`, and zero-content `aristoteles.oikos.*` spans.
