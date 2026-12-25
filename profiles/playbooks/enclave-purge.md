# Cryptographic Enclave Purge (`/enclave-purge`)

Cryptographically shred a completed `engagement_airgap` or `pdk_nda_airgap` enclave across
PostgreSQL RLS partitions, Noesis DuckDB packs, and Praxis worktree bundles:

- Obtain an explicit Ed25519-signed purge order via `modulo/enclave_purge_order` and
  `modulo/sign_inbox_receipt` (`require_ed25519_inbox_receipts = true`) before executing
  `oikos/purge_enclave_store`.
- Confirm zero residual mounts or snapshots via `basanos-mcp/policy_reachability_diff` and
  `oikos/backup_restore_manifest_lens`.
- Enforce `PrefixGuard` and zero-content OTLP spans (`SAB-OPS-04`: never log `raw_file_path` or
  `nda_pdk_name`).
