---
type: Security
title: "Authority and the fence"
description: "How kernel grants decide what a run can reach, and how a superseded worker is stopped from acting."
tags: [authority, grants, fence, security]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:35:58.704Z
sources:
  - id: openwiki-source-048ad2883bb070651b73ef5f
    resource: repo://src/praxis_harness/authority.py
  - id: openwiki-source-5d3eb2022bb994e6df714457
    resource: repo://src/praxis_harness/executor.py
  - id: openwiki-source-702113e66962f425ac18dee1
    resource: repo://src/praxis_harness/fence.py
generated: { by: "claude-code", at: "2026-12-23T21:35:58.704Z" }
---

# Authority and the fence

Two questions are asked before anything happens in a run: *may this process do it?* and *may this worker still act?* The first is answered by the grant view, the second by the fence.

## Grants

The kernel attaches the valid grants of a process to each dispatch as `authority_json`. `GrantView` reads them and never adds any. Without a view there are no grants, and everything optional stays closed. A malformed view refuses the run.

| Reach | Grant |
| --- | --- |
| Every tool of every server | `executor:execute:*` or `mcp:call:*` |
| Every tool of a server | `executor:execute:mcp:<server>` or `mcp:call:<server>/*` |
| One tool | `executor:execute:mcp:<server>/<tool>` or `mcp:call:<server>/<tool>` |
| The whole network for commands | `network:connect:*` |
| Single hosts, through the egress proxy | `network:connect:<host>` |
| A provider chosen by a route | `executor:execute:provider:<name>` or `executor:execute:*` |
| A secret | `secret:read:<name>` |

The two spellings for tools exist because nodes of a version 2 Praxis graph hold `mcp` grants, while all other processes hold `executor` grants. `mcp:call:<server>`, without a tool, matches nothing, as in Praxis itself.

A [profile](../capabilities/profiles-and-playbooks.md) can narrow the MCP scopes further. The check is then an intersection: a tool has to be in the grant and in the profile.

## The fence

A `Fence` belongs to one worker generation. It is revoked once and never restored. The [worker lifecycle](../architecture/worker-lifecycle.md) lists the reasons.

Revoking calls the listeners synchronously. The executor's listener kills the sandbox processes, aborts the MCP connections and cancels the tasks of all running attempts. In addition, code that has an effect calls `fence.check()` first, which raises `FenceRevoked` after a revocation. That covers:

- writing the ledger and checkpoints,
- storing artifacts,
- calling an MCP tool,
- asking for a child process,
- accepting steering.

The fence is the worker's own protection and not the only one. The kernel refuses results from superseded generations independently, so even a worker that notices the loss late cannot publish a result. What the local fence adds is an early stop: no more commands, no more tokens.

One gap is inherent: an MCP call that was already sent when the fence was revoked may still take effect on that server.

## When you extend the harness

- Put `fence.check()` directly before each new write or remote effect.
- Read permissions from `GrantView`, never from the configuration. The configuration says what exists; the grant says who may use it.
- Refuse with a stable code when a grant is missing, and do so before opening a connection.

Tests: `tests/test_bridge.py` for grants, `tests/test_worker.py` and `tests/test_cancel_and_metrics.py` for the fence.
