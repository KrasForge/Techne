---
type: Guide
title: "Techne quickstart"
description: "What Techne is, how to run a worker, a local run and the tests, and which wiki page answers which question."
tags: [quickstart, navigation, techne]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:35:58.704Z
sources:
  - id: openwiki-source-05ccef8d4cf1698187f20464
    resource: repo://pyproject.toml
generated: { by: "claude-code", at: "2026-12-23T21:35:58.704Z" }
---

# Techne quickstart

Techne is the agent harness for [Praxis](https://github.com/KrasForge/Praxis). Praxis is the kernel: it owns processes, grants, budgets, contracts and the final verdict on a result. Techne runs the model. It takes one attempt of a process, drives a language model through turns and tool calls inside a sandbox, and hands the workspace back for verification.

The repository ships two Python packages and two commands:

| Package | Command | Job |
| --- | --- | --- |
| `praxis_harness` | `praxis-harness` | The worker: registration with Praxis, model loop, tools, sandbox, checkpoints |
| `techne` | `techne` | Local runs with the same executor, and the offline planes: capture, compose, simulation, model weights |

## Run a worker

Python 3.11 or later, [uv](https://docs.astral.sh/uv/) and Bubblewrap are needed. The Praxis runtime is a dependency pinned to one Git commit.

```sh
uv sync
cp examples/worker.toml worker.toml   # edit it, then export the token variables it names
uv run praxis-harness check --config worker.toml
uv run praxis-harness serve --config worker.toml
```

`check` loads the configuration, profiles and playbooks and reports what is wrong without contacting the registry. `serve` registers with the Praxis host and starts to accept dispatches. See [Deployment](operations/deployment.md).

## Run without a kernel

```sh
uv run techne run "find the failing test" --config worker.toml --workspace ./repo --limit wall_seconds=600
uv run techne resume PROCESS --message "try the other branch"
uv run techne replay PROCESS
```

This uses the same executor and the same sandbox, but nobody verifies the result: there is no kernel. See [Local runs](operations/local-runs.md).

## Run the tests

```sh
uv run pytest -m "not live and not laplace"
uv run ruff check .
uv run mypy
```

`live` tests call a real model provider. `laplace` tests record programs in QEMU. Both are opt-in; see [Tests and gates](testing/tests-and-gates.md).

## Where to look

| Question | Page |
| --- | --- |
| How do the parts fit together? | [System overview](architecture/overview.md) |
| How does a worker register, renew its lease and shut down? | [Worker lifecycle](architecture/worker-lifecycle.md) |
| What happens in a turn, and which outcomes exist? | [An agent run](architecture/agent-run.md) |
| Why was a run refused with a prefix error? How are providers called? | [Prompt and providers](context/prompt-and-providers.md) |
| Where did my large tool result go? | [Large results](context/large-results.md) |
| Why can the agent not use a tool? | [Authority and the fence](security/authority-and-fence.md), [MCP bridge](capabilities/mcp-bridge.md) |
| How do commands reach the network, and where are secrets? | [Sandbox and secrets](security/sandbox-and-secrets.md) |
| How does a run resume after a pause or a crash? | [Checkpoints and the ledger](state/checkpoints-and-ledger.md) |
| How do I specialise an agent? | [Profiles and playbooks](capabilities/profiles-and-playbooks.md) |
| How does an agent split work? | [Delegation](capabilities/delegation.md) |
| What does a run cost? | [Metrics and cost](operations/metrics-and-cost.md) |
| What do the offline tools do? | [Capture](planes/capture.md), [Compose](planes/compose.md), [Simulation](planes/simulation.md), [Model weights](planes/model-weights.md) |
