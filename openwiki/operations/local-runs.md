---
type: Operations
title: "Local runs without a kernel"
description: "techne run, resume, cost, replay, eval, check and skeleton, and where their state is kept."
tags: [cli, local, resume, replay]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:35:58.704Z
sources:
  - id: openwiki-source-f804181c3bc94ca4440f03b9
    resource: repo://src/praxis_harness/local.py
  - id: openwiki-source-1e1d19193ce1b4c2b8866cf4
    resource: repo://src/techne/cli.py
generated: { by: "claude-code", at: "2026-12-23T21:35:58.704Z" }
---

# Local runs without a kernel

`techne run` starts an agent in a directory on your own machine. It uses the same executor, tools, sandbox, ledger and limits as a worker. What is missing is the kernel: nobody verifies the result, and nobody but you grants authority.

```sh
uv run techne run "find the failing test" --config worker.toml --workspace ./repo --limit wall_seconds=600
uv run techne resume PROCESS --message "try the other branch"
uv run techne resume PROCESS --phase prove
```

The configuration file is the worker's. Settings for the registry and the kernel are not needed.

## Authority

A local run has exactly these grants:

- those given with `--grant RESOURCE:ACTION:SCOPE`, such as `network:connect:api.example.org`;
- the tools of `--profile`;
- the model providers in the configuration.

Everything else is closed, including the network. The agent works directly in `--workspace`. There is no staging copy, so use a clean Git checkout.

## State

State is kept in `$XDG_STATE_HOME/techne`, or `~/.local/state/techne`, or the directory given by `--state`:

- `worker.db`: checkpoints and ledger;
- `runs/<process>.json`: how the run was started, so that a resume builds the same prompt;
- `runs/<process>.lock`: prevents two runs of the same process;
- `sessions/<process>.json`: a readable summary, rewritten at every step.

The state must not be inside the workspace (`state_inside_workspace`), because an agent could then change its own ledger. A workspace with symbolic links is refused (`workspace_symlink`), because a checkpoint cannot cover what a link points to.

## Stopping and resuming

The first Ctrl-C pauses at the next turn boundary. The second ends the run at once. Both can be continued with `techne resume`: finished tool calls do not run again. See [Checkpoints and the ledger](../state/checkpoints-and-ledger.md).

Changing files in the workspace between pause and resume makes the resume fail with `checkpoint_integrity_failed`, because the model would continue from a state that no longer exists.

## Other commands

| Command | Purpose |
| --- | --- |
| `techne cost [PROCESS]` | Tokens, cache use and USD per run |
| `techne replay PROCESS` | The verified ledger step by step; `--session` prints the `techne.session-v2` document |
| `techne eval FILES` | Rank models from telemetry, see [Metrics and cost](metrics-and-cost.md) |
| `techne check --config FILE` | Check sandbox, TLS files, playbooks and profiles |
| `techne skeleton FILE` | Source code with its function bodies cut out |

`cost` and `replay` also read a worker's `data_dir` through `--state`.

Errors with a known code are printed and exit with status 2. An unexpected exception is shown as a traceback.

## Limits

[Delegation](../capabilities/delegation.md) needs a kernel. `[secrets]` needs a worker, because the kernel's grants decide who may read a secret.

Tests: `tests/test_techne_cli.py`.
