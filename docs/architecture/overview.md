---
type: Architecture
title: "System overview"
description: "The two packages, the split of responsibility between the Praxis kernel and the harness, and the path of one attempt."
tags: [architecture, praxis, worker, executor]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:35:58.704Z
sources:
  - id: openwiki-source-5d3eb2022bb994e6df714457
    resource: repo://src/praxis_harness/executor.py
generated: { by: "claude-code", at: "2026-12-23T21:35:58.704Z" }
---

# System overview

Techne is one half of a two-part system. The split decides where to look when something goes wrong.

| Praxis kernel | Techne worker |
| --- | --- |
| Owns the process, its contract, its grants and its budget | Holds one dispatched attempt at a time per unit of capacity |
| Issues a worker generation and a lease | Renews the lease and stops acting when it is lost |
| Verifies the returned workspace and decides approval | Reports an outcome, never a verdict |
| Creates child processes | Asks for them |
| Journals the process | Journals every model answer and tool call of the attempt |

The harness treats everything it receives as a limit. Grants, profiles and ceilings from different sources are combined to the narrowest; nothing on the worker widens what the kernel allowed.

## Main parts

- **Worker daemon** (`worker.py`, `cli.py`): the HTTP listener for the kernel, registration, heartbeats, steering and draining. See [Worker lifecycle](worker-lifecycle.md).
- **Executor** (`executor.py`): one `AgentExecutor` holds all running attempts. It admits a request, runs the turn loop and produces the outcome. See [An agent run](agent-run.md).
- **Model drivers** (`providers/`, `prefix.py`): stream one turn from a provider and keep the prompt prefix byte-identical. See [Prompt and providers](../context/prompt-and-providers.md).
- **Tools** (`tools.py`, `bridge.py`): the model always sees the same nine tools. Everything else is reached through the [MCP bridge](../capabilities/mcp-bridge.md).
- **Containment** (`authority.py`, `fence.py`, `sandbox.py`, `egress.py`, `scrub.py`): see [Authority and the fence](../security/authority-and-fence.md) and [Sandbox and secrets](../security/sandbox-and-secrets.md).
- **State** (`checkpoint.py`, `ledger.py`): one SQLite store per worker, `worker.db`. See [Checkpoints and the ledger](../state/checkpoints-and-ledger.md).

The `techne` package reuses the executor for [local runs](../operations/local-runs.md). Its four planes do not take part in an agent run. They are offline command-line tools and small servers with their own contracts.

## The path of one attempt

1. The kernel sends a dispatch to `POST /v1/worker`. Praxis's own worker node handles the durable protocol; the harness only plugs in its executor.
2. `AgentExecutor.start` checks the fence, the workspace path, the grants, the profile, the limits, the model and the sandbox. Any problem refuses the attempt with a reason before the first model request.
3. The first message, holding the objective and the inputs, is scrubbed of secrets, and a `start` record goes to the ledger.
4. The loop alternates between model turns and tool calls. Each turn boundary is checkpointed.
5. The run ends with an outcome. The sandbox processes are killed, the connections closed and an `outcome` record written with the digest of the workspace.
6. The kernel fetches the result, runs its own checks, and reports its verdict back for the metrics.

## Rules that hold everywhere

- **Fail closed, before turn 1.** A wrong profile, an unmeasurable cost ceiling or a missing sandbox is a refusal, not a warning.
- **No write after the fence.** Once a generation is superseded, the harness writes neither ledger nor checkpoint for it.
- **The past does not change.** Guidance, phases and playbooks that arrive during a run are appended as new messages. Earlier bytes of the prompt stay as they are, which also keeps the provider's prompt cache valid.
- **Large or secret data stays out of the transcript.** Results over 2 KiB become [artifacts](../context/large-results.md), and secrets are replaced by markers.
