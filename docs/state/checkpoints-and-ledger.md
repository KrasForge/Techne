---
type: Architecture
title: "Checkpoints, ledger and resume"
description: "What worker.db stores, how a paused or crashed run continues, and which mismatches refuse a resume."
tags: [checkpoint, ledger, resume, crash-recovery]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:35:58.704Z
sources:
  - id: openwiki-source-b38c10bbf46705a05acfeeb6
    resource: repo://src/praxis_harness/checkpoint.py
  - id: openwiki-source-5d3eb2022bb994e6df714457
    resource: repo://src/praxis_harness/executor.py
  - id: openwiki-source-f0e27fadfa054946532329ad
    resource: repo://src/praxis_harness/ledger.py
generated: { by: "claude-code", at: "2026-12-23T21:35:58.704Z" }
---

# Checkpoints, ledger and resume

Both stores live in `worker.db`, a Praxis `SQLiteStore`. They answer different questions: the checkpoint says *where a run was* at its last turn boundary, the ledger says *how it got there* and what happened after it.

## Checkpoints

At every turn boundary the latest `RunSnapshot` of the process is replaced. It is a closed, canonical JSON document, `techne.checkpoint` version 1, with:

- the turn number and the digest of the frozen prompt head;
- the complete transcript in a provider-neutral form, with its digest;
- the digest of the workspace, but not the files;
- the position in the steering journal.

At a boundary every tool call has its result, so the list of pending calls is always empty. Reading is strict: an unknown field, another schema, a wrong transcript digest or a form that is not canonical gives `checkpoint_integrity_failed`.

Steering messages, playbooks and phase changes are kept in an append-only journal, `harness_steers`. They are applied at the next boundary, also when that boundary belongs to a later attempt. A message can have 8,000 characters.

## The ledger

`TurnLedger` appends one row per event:

| Kind | Written |
| --- | --- |
| `start` | When an attempt begins |
| `model` | After each model answer, with usage and cost |
| `intent` | Before a tool call |
| `result` | After it, with the digest of the workspace |
| `progress`, `phase` | At a turn boundary |
| `outcome` | At the end |

Every row contains a SHA-256 over the row before it, and database triggers refuse updates and deletes. A changed row makes reading fail. This detects accidental and casual changes. It does not stop somebody with write access to the file from computing a complete new chain.

A dispatch that does not resume starts over. Older runs of the process remain in the ledger, but their turns and costs no longer count.

## Resuming

With `metadata.harness.resume = true`, or Praxis's `restore`, the executor loads the checkpoint and compares:

1. The prompt head, rebuilt from the current configuration, has the same digest. Another playbook, constitution or tool list refuses the resume.
2. The workspace has the recorded digest.

Only then is the model asked. The restored transcript also primes the [prefix guard](../context/prompt-and-providers.md), so the provider's cache can still be used.

## After a crash

A crash can hit the middle of a turn. The ledger decides for each tool call:

- It has a result: the result is reused.
- It has an intent, but no result: it is **not** repeated. The model is told `interrupted`, that the effects are unknown, and to check the workspace.
- It has neither: it runs normally.

The model's answer is not requested or paid for again.

A crashed attempt never returned its workspace, so the kernel dispatches an older copy. The directory of the crashed attempt is still on this worker. It is used if its digest matches the ledger, or if a tool was running at the crash and no digest can exist. This works only on the same worker with the same `data_dir`. On another one the resume is refused rather than continued from the wrong files.

## Watch out for

- Symbolic links in the workspace make a checkpoint impossible, because their targets would not be covered.
- Files changed by hand between pause and resume refuse the resume.
- Telemetry files are excluded from the ledger's digest, since they are written during the turn.

`techne replay` and `techne cost` read the ledger; see [Local runs](../operations/local-runs.md).

Tests: `tests/test_checkpoint.py` kills a paused worker with SIGKILL and resumes on a new generation. `tests/test_ledger.py` covers crashes inside a turn.
