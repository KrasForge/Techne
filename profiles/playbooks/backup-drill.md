# Clean-Room Backup & Bit-Rot Verification Drill (`/backup-drill`)

Verify snapshot cryptographic integrity inside an ephemeral `net_none` Praxis cell (`SAB-OPS-06`):

- Inspect snapshot ages, WAL continuity, and prior restore receipts with
  `oikos/backup_restore_manifest_lens`.
- Run `oikos/run_backup_restore_drill` to mount and verify PostgreSQL PITR, DuckDB, Restic, and
  Git bundles. Any checksum or bit-rot mismatch MUST fail verification and post a high-priority
  Modulo Reviewer Inbox alert (`modulo/post_inbox_card`).
- Enforce `PrefixGuard` and zero-content `aristoteles.oikos.*` spans (never log raw file paths).
