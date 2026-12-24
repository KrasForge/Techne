---
type: Capability
title: "The MCP bridge"
description: "How nine frozen tools reach any number of MCP servers, with discovery, connections and failure behaviour."
tags: [mcp, tools, discovery, connectors]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:35:58.704Z
sources:
  - id: openwiki-source-c84870245c148b16e825017c
    resource: repo://src/praxis_harness/bridge.py
  - id: openwiki-source-5a92a97392394e2180eadd7d
    resource: repo://src/praxis_harness/tools.py
generated: { by: "claude-code", at: "2026-12-23T21:35:58.704Z" }
---

# The MCP bridge

The model always sees the same nine tools, however many servers are connected. Their schemas are part of the frozen [prompt prefix](../context/prompt-and-providers.md), so adding a server changes neither the prompt nor the provider's cache.

| Tool | Purpose |
| --- | --- |
| `workspace_exec` | Run a command in the [sandbox](../security/sandbox-and-secrets.md), 1 to 600 seconds |
| `workspace_fs` | Read, write and list files, and show skeletons of source files |
| `read_artifact_slice` | Read part of a [stored result](../context/large-results.md) |
| `discover_capabilities` | Search the connected MCP servers, or show one tool's schema |
| `invoke_capability` | Call one tool of one server |
| `noesis_gateway` | Shortcut to the default Noesis server |
| `attach_evidence` | Write a claim with its citations for the kernel |
| `stage_effect` | Propose an effect for the kernel to decide on |
| `delegate_subprocess` | Ask for [child processes](delegation.md) |

## Connectors

Each `[mcp.<name>]` section of the worker configuration is a `Connector`. The transport is `http` (streamable HTTP, optionally with a bearer token and mutual TLS) or `stdio`. In a stdio command, the argument `{workspace}` is replaced by the directory of the run, so that a server can be limited to it. It may not be the program itself.

`discovery` says how the tools of a server are found:

- `live`: search the server's own tool list.
- `catalog`: call `catalog_search` on a Noesis catalog, which answers for several Noesis servers.
- `none`: not searched, but it can be called by name.

## Discovery

`discover` asks all relevant servers at the same time and returns at most eight compact rows. Live tools are scored by the search terms in name and description, with matches in the name weighing more. Only tools that the run may use appear: granted by the kernel, listed in the profile and part of the current phase. A server that does not answer is named under `unavailable` and hides nothing else.

The full input schema of a tool is loaded only on request, one at a time. For a tool that the run may not see the answer is `not_found`.

## Invocation

The checks run in this order, all before a connection is opened:

1. The arguments have the right types, else `invalid_invocation`.
2. The tool is granted, else `capability_not_granted`.
3. It belongs to the current phase, else `capability_not_in_phase`.
4. The server is configured, else `unknown_server`.
5. The [fence](../security/authority-and-fence.md) still holds.

Errors reach the model as `{"error": code}`, so it can try another way.

## Connections

A connection is opened on first use and kept for the run. Each one belongs to its own task, because the MCP SDK requires that the task that opened a transport also closes it. This is also what allows connections to open in parallel.

- No connection within 20 seconds gives `server_unavailable`. The next call tries again.
- A connection that dies during a call gives `server_connection_lost` instead of waiting forever.
- A cancelled run drops all connections at once.

There is one special case: Metron answers large requests with a digest and the URI of the whole answer. The bridge reads the whole answer, and the normal 2 KiB limit then applies.

## Adding a server

Add an `[mcp.<name>]` section, then grant the tools in Praxis. For a specialist agent also list them in a [profile](profiles-and-playbooks.md). No code change is needed. `examples/worker.toml` has sections for Noesis, Morphe, Laplace, Chora and Modulo.

Tests: `tests/test_bridge.py` for authority, discovery and failures, and `tests/test_router.py` for the profiles against fake servers.
