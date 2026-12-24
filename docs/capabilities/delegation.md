---
type: Capability
title: "Delegation and fan-out"
description: "Child processes, parallel lanes with an output schema, and how their answers are reduced for the parent transcript."
tags: [delegation, fanout, subagents, schema]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:35:58.704Z
sources:
  - id: openwiki-source-5d3eb2022bb994e6df714457
    resource: repo://src/praxis_harness/executor.py
  - id: openwiki-source-de88886162236b896b88557a
    resource: repo://src/praxis_harness/fanout.py
generated: { by: "claude-code", at: "2026-12-23T21:35:58.704Z" }
---

# Delegation and fan-out

An agent can hand part of its work to another agent with the tool `delegate_subprocess`. The harness never starts the child itself. It asks the kernel, which creates a normal child process with its own attempt, workspace, grants and verification. The answer returns to the parent only when the kernel has approved it.

## One child

A call without `lanes` starts one child:

- `objective` (required) and `inputs`.
- `capabilities`: strings of the form `<resource>:<action[,action]>:<scope>`, such as `network:connect:api.openalex.org`. A malformed string is refused as `invalid_capability`.
- `budget_fraction`: the share of the parent's remaining budget, 0.25 by default.
- `output_schema`: optional; makes the answer typed.

The kernel checks that every capability fits inside a grant of the parent. If one does not, there is no child, and the model sees the kernel's error, for example `delegation_widens_authority`.

An approved child returns its ID, state, summary and artifact references. For any other child the parent sees the state and the reason, not the text: unverified output must not steer the lead agent.

## Fan-out

With `lanes` the call starts 1 to 10 children at the same time. `inputs`, `capabilities` and `output_schema` may be given once for all lanes; a lane overrides them for itself. An `objective` next to `lanes` is an error.

- Every lane needs an output schema, its own or the shared one. Otherwise the call fails with `lanes_need_an_output_schema`.
- `budget_fraction`, at most 0.5 and 0.5 by default, is divided equally between the lanes.
- A failing lane does not stop the others. It becomes a `rejected` row with its reason.
- If the parent's run is cancelled, all lanes are cancelled.

## Typed answers

Schemas are JSON Schema 2020-12 documents of at most 16 KiB. References that point outside the document are refused, because nothing is ever fetched. The harness adds an instruction to the objective: reply with one JSON value and stay under 350 words. The limit has a reason: Praxis passes on only the first 400 words of an answer, so longer JSON would arrive cut off and fail to parse.

An answer that is not JSON gives `output_not_json`. One that violates the schema gives `output_schema_mismatch at <path>`. In both cases the text stays out of the parent's transcript.

## Keeping the answer small

`reduce_lanes` divides 6 KiB equally between the lanes. An output larger than its share is stored as an [artifact](../context/large-results.md), and the row holds the handle instead. The result lists the rows in lane order, with the number of accepted and rejected lanes.

## What to plan for

- The kernel places a child like any other process. A single worker with capacity 1 cannot run a child while the parent occupies it: use a capacity of at least 2, or more workers.
- [Routing](profiles-and-playbooks.md) can give children a cheaper model through `subagent_models`.
- A child works in the phase its parent is in.
- [Local runs](../operations/local-runs.md) have no kernel, so they cannot delegate.

Tests: `tests/test_delegation.py` for single children and `tests/test_fanout.py` for schemas, budgets and size limits.
