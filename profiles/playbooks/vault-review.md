# Local-Only Personal Vault Weekly Review (`/vault-review`)

Execute the local-only `personal_vault` (`TLP:RED`) weekly retrospective across `life.journal`,
`life.ledger`, and `knowledge.spaced_review` through `@modulo/core`:

- Strictly forbid external/cloud LLM egress (`personal_vault_allow_cloud_llm = false`,
  `CUSTODY_EGRESS_DENIED`, `SAB-LIFE-02`) and forbid direct DB queries bypassing `@modulo/core` RLS
  (`SAB-LIFE-03`).
- Sweep numeric cashflow/runway parameters via `chora/chora_run_sweep` (zero PII text) and keep the
  FSRS review queue (`modulo/life_review_queue`) within `daily_review_budget_minutes`.
- Enforce `PrefixGuard` and zero-content OTLP spans (`SAB-OPS-04`: never emit `journal_title`,
  `raw_prompt_snippet`, or `raw_file_path`).
