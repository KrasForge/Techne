# Cross-Domain Reviewer Inbox Triage (`/inbox-triage`)

Batch, deduplicate, and dependency-rank pending human gates across Domains I–V inside `@modulo/core`:

- Fetch pending cards via `modulo/list_inbox_queue` and rank critical blockers via
  `logos/solve_cutset_or_frontier` so each signed decision unblocks the maximum downstream Praxis
  ProcessGraphs.
- Record cryptographic Ed25519 approval receipts via `modulo/sign_inbox_receipt` only upon explicit
  human instruction (`require_ed25519_inbox_receipts = true`).
- Enforce `PrefixGuard`, `personal_vault_allow_cloud_llm = false`, and zero-content OTLP telemetry.
