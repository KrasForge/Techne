---
type: Capability
title: "Profiles, playbooks and routing"
description: "Specialist profiles, pinned playbooks, phases and the choice of a model for a process."
tags: [profiles, playbooks, routing, phases]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:35:58.704Z
sources:
  - id: openwiki-source-826c10e69eeeeaa49ea57720
    resource: repo://profiles/root-cause-debugger.toml
  - id: openwiki-source-5d3eb2022bb994e6df714457
    resource: repo://src/praxis_harness/executor.py
  - id: openwiki-source-10af6a66144389aaf3487221
    resource: repo://src/praxis_harness/playbooks.py
  - id: openwiki-source-fad893701776720b1a9b8ec3
    resource: repo://src/praxis_harness/profiles.py
  - id: openwiki-source-431859361358d3c495b8011c
    resource: repo://src/praxis_harness/routing.py
generated: { by: "claude-code", at: "2026-12-23T21:35:58.704Z" }
---

# Profiles, playbooks and routing

These three features specialise a general agent. None of them grants anything: the tools of a run are those in the kernel's grant *and* in the profile *and* in the current phase.

## Playbooks

A playbook is a Markdown file with instructions, at most 64 KiB, pinned by SHA-256 in `[playbooks.<name>]`. All of them are read and checked when the worker starts. One mismatch, unreadable file or invalid pin refuses the whole library with `playbook_not_verified`.

A process asks for playbooks by hash, not by name: `metadata.harness.playbooks = ["sha256:<hex>"]`, at most 16 and without duplicates. They are appended to the system prompt in the order requested, before the prompt is frozen. A playbook that is attached during a run arrives as a message instead, so the prompt prefix does not change.

## Profiles

A profile is a TOML file in `profiles_dir`; a process selects it with `metadata.harness.profile`. The file is closed: unknown keys are errors.

| Key | Rule |
| --- | --- |
| `name` | Equal to the file name |
| `version`, `task_class`, `description` | Non-empty strings |
| `scopes` | Distinct `<server>/<tool>` names, no wildcards |
| `playbook` | `path` below the profile's directory, and `sha256` |
| `phases`, `first_phase` | Optional; together they must cover every scope |
| `limits` | Optional ceilings, see [Metrics and cost](../operations/metrics-and-cost.md) |

The repository ships nine:

| Profile | For |
| --- | --- |
| `epistemic-researcher` | Research with Noesis and Metron, read-only |
| `root-cause-debugger` | Finding the first wrong write in a Laplace recording, and checking the explanation with Logos |
| `native-bug-fixer` | Recording a native program in Laplace, finding the bug and repairing the source |
| `hardware-engineer` | Enclosures and boards with Morphe and Chora |
| `security-auditor` | Security review |
| `sim-system` | From a drawing or model to its tipping point, with Chora 2 |
| `stress-test` | Broken rules, with proofs in Logos and sweeps in Chora 2 |
| `capacity-tune` | Settings for a worker pool, checked on Chora 2's twin before anyone changes the real one |
| `co-design` | A device whose parts fit in Morphe and stay cool in Chora 2 |

A mission such as `/sim-system` is a process with that profile. There is no separate file for chains of missions: a chain is a workflow in Praxis.

`Profile.capabilities()` lists the smallest set of grants that a kernel must give for the profile. `techne run` uses it to turn `--profile` into authority.

## Phases

Phases stop an agent from skipping steps. In `root-cause-debugger`, `reproduce` offers the Laplace tools and `prove` the Logos checks with only a few Laplace reads. Tools outside the phase are neither found nor callable. The switch comes from outside, through the [steering route](../architecture/worker-lifecycle.md) or `techne resume --phase`; the model cannot switch by itself.

## Choosing the model

1. `metadata.harness.model` names `<provider>/<model id>` directly.
2. Otherwise, a `[routing.<task_class>]` section that matches `metadata.harness.task_class` applies. The first model whose provider is configured and granted wins. A child process uses `subagent_models` if the route has them.
3. Otherwise `default_model` is used.

A route in which no provider is granted is an error, `provider_not_granted`. It does not fall back to the default model.

## Changing a playbook

Editing the file changes its hash. Update `sha256` in the profile or worker configuration in the same commit, and raise `version`. `praxis-harness check` prints the digest it found. Checkpoints hold the digest of the whole prompt head, so a paused run cannot resume with an edited playbook.

Tests: `tests/test_playbooks_routing.py`, and `tests/test_router.py` for the shipped profiles.
