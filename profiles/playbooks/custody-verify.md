# Cross-Tier Custody & Tetragon Policy Audit (`/custody-verify`)

Verify 100% true-positive enforcement across `engagement_airgap`, `pdk_nda_airgap`, and
`personal_vault` enclaves (`SAB-LIFE-02`, `SAB-LIFE-03`, `SAB-HW-06`):

- Inspect mount/socket reachability via `basanos-mcp/policy_reachability_diff` and replay synthetic
  cross-tier egress probes against Cilium Tetragon rules via `basanos-mcp/monitor_dryrun_replay`
  and `oikos/check_tetragon_policies`.
- Confirm zero unencrypted secret mounts and zero direct PostgreSQL bypasses outside `@modulo/core`.
- Enforce `PrefixGuard`, `personal_vault_allow_cloud_llm = false`, and zero-content OTLP spans.
