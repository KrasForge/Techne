# Custody-Preserving Session Distillation (`/distill-session`)

Distill completed Domains I–V work or local `personal_vault` sessions into atomic decision records,
FSRS review cards, and ADR-009 bitemporal `CHORAVP1` knowledge edges:

- Preserve source `custody_tier` verbatim across all Modulo drafts (`modulo/stage_draft`) and
  Noesis entries (`noesis/add`). When `custody_tier == "personal_vault"`, enforce local-weights-only
  execution (`personal_vault_allow_cloud_llm = false`, `CUSTODY_EGRESS_DENIED`, `SAB-LIFE-02`).
- Link every distilled claim to a SHA-256 commit, trace, or document locator (`noesis/verify`).
- Enforce `PrefixGuard` and zero-content OTLP spans (never log `journal_title` or `raw_prompt_snippet`).
