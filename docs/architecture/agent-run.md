---
type: Architecture
title: "An agent run, turn by turn"
description: "Admission checks, the turn loop, outcomes, pausing, cancelling, steering and phases in AgentExecutor."
tags: [executor, turns, outcomes, cancel, pause]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:46:19.352Z
sources:
  - id: openwiki-source-5d3eb2022bb994e6df714457
    resource: repo://src/praxis_harness/executor.py
generated: { by: "claude-code", at: "2026-12-23T21:46:19.352Z" }
---

# An agent run, turn by turn

`AgentExecutor` in `executor.py` implements the Praxis executor interface: start, collect the result, cancel, checkpoint and restore. Each attempt has a `_RunState` with its transcript, turn count, spending, phase and unfinished tool calls.

## Admission

`start` is idempotent per attempt: the same request again answers `duplicate`, a different one under the same attempt ID `identity_conflict`. After that, everything that can be wrong with the request is checked before the first model call:

- `worker_fenced`, `workspace_mismatch`, `invalid_authority_view`
- errors in the profile, playbooks, limits or route, and `unknown_phase`
- `prompt_prefix_mutated`: the frozen head is not canonical, or holds a current timestamp
- `model_unavailable`: no configured model that the grants allow
- `price_not_configured`: there is a cost ceiling, but no price for the model
- `isolation_unavailable`, or a secret error: no usable sandbox
- `checkpoint_not_found` and `checkpoint_integrity_failed`, for a resume

Limits from the worker, the request and the profile are merged to the strictest. A profile also narrows the MCP scopes of the grant.

## The turn loop

`_turns` repeats these steps:

1. **Run the pending tool calls, one after another.** An `intent` record is written before each call and a `result` record after it. A `ToolError` becomes `{"error": code}` for the model; it does not end the run.
2. **Finish** if the last turn was an answer.
3. **Count unproductive turns.** A turn counts when every call failed, or when calls and results are identical to the last turn's. Any other turn resets the counter.
4. **Apply steering** that arrived in the meantime, as `user` messages at the end, and a phase change with it.
5. **Save a checkpoint** of the transcript and the workspace digest.
6. **Stop** if a pause was asked for, the turn limit is reached or a ceiling is exceeded.
7. **Ask the model** for the next turn, record usage and cost, and append the scrubbed answer.

The transcript stores scrubbed arguments, while the tools run with the arguments that the model gave.

If the provider's output limit cuts off a turn without tool calls, it does not count as an answer. The model is told to go on once. A second cut in a row ends the run.

## Outcomes

| Status | Reason | Meaning |
| --- | --- | --- |
| completed | `harness_completed` | The model gave an answer. The kernel still has to verify the work |
| partial | `harness_paused` | Paused at a boundary, can be resumed |
| partial | `harness_turn_limit` | `max_turns` reached |
| partial | `harness_budget_exhausted` | A ceiling was reached; its name is in `stderr` |
| partial | `harness_answer_cut_off` | Two cut-off answers in a row |
| partial | `worker_fenced` | The generation lost its lease |
| failed | `prompt_prefix_mutated` | The prompt changed before its end: a harness bug |
| cancelled | `harness_cancelled` | Cancelled by the kernel or a user |
| unavailable | `harness_model_error` | Any other exception, usually from the provider. Marked retryable |

Because the last row covers every unexpected exception, a bug in the harness can also show up as `harness_model_error`.

The wall-clock ceiling runs as a timer and cuts into a turn. The other ceilings are checked at turn boundaries. The cost ceiling looks at what was already spent, so the last turn can go over it; see [Metrics and cost](../operations/metrics-and-cost.md).

## Pause, cancel, fence

- **Pause** waits for the turn boundary and leaves a checkpoint to [resume](../state/checkpoints-and-ledger.md).
- **Cancel** kills the sandbox process groups, aborts MCP calls and cancels the task, which closes the provider connection. The caller waits at most 0.2 seconds for the task to end.
- **A revoked fence** does the same for all running attempts, and no outcome is journaled.

## Phases

With a [profile](../capabilities/profiles-and-playbooks.md) that defines phases, the bridge offers only the tools of the current one. A switch arrives as a message at a turn boundary, is journaled, and leaves the frozen head alone. A child process starts in the phase of its parent; the model cannot choose another one for it.

## Tests

`tests/test_executor.py` covers admission and the loop, `tests/test_checkpoint.py` pause and resume. `tests/test_cancel_and_metrics.py` asserts that a lost lease ends a model stream and a compiler within 250 ms.
