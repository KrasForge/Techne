---
type: Plane
title: "Compose: cited documents and gated builds"
description: "composition.v1 documents, citations locked to Noesis evidence, deterministic multi-target builds and the release gate."
tags: [compose, citations, publishing, reproducible-builds]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:35:58.704Z
sources:
  - id: openwiki-source-6ed4520709882ce1c074e8d2
    resource: repo://src/techne/compose/authoring.py
  - id: openwiki-source-c2b14f90af5e1f83f65329a2
    resource: repo://src/techne/compose/build.py
  - id: openwiki-source-71a8b0152a559a8350502500
    resource: repo://src/techne/compose/citations.py
generated: { by: "claude-code", at: "2026-12-23T21:35:58.704Z" }
---

# Compose: cited documents and gated builds

The compose plane writes documents in which every factual statement stays connected to its evidence. A release that contains an unsupported or outdated claim is not built.

## The document

A `composition.v1` file is JSON in exactly one byte form; `techne compose fmt` produces it. The document consists of blocks (`section`, `paragraph`, `callout`, `quote`, `list`, `figure`), each with a stable ID and an epistemic role:

| Role | Obligation in a release |
| --- | --- |
| `cited_fact`, `quote` | Citations that Noesis supports |
| `derived_figure` | Traces to a verified [simulation](simulation.md) |
| `author_thesis`, `open_question`, `structural` | None |

The author declares the role, and the tool cannot detect a fact that is labelled as a thesis. Stable IDs allow `techne compose diff` to report changes by meaning: moved blocks, changed roles, and added or removed citations.

## Citations

`techne compose lock` resolves each citation to a Noesis evidence bundle, stores a copy by content under `.compose/bundles/` and records its digest, source revision and status in `citations.lock.json`. `techne compose audit` compares the lock with the present state of Noesis and finds:

- claims that are contradicted or no longer exist;
- retracted sources;
- sources that changed after the lock.

At present the command line reads bundles from a directory (`--noesis DIR`). It does not query a live Noesis server.

## The gate

`techne compose build --release` stops at any open finding, and names the block and the location in the source. The only way around it is an override receipt signed with HMAC, which stays visible in the export. The export contains all the proofs. `techne compose verify-export` checks it offline, without Noesis.

## The build

The targets are `pdf`, `html`, `deck` and `av` (narration and timeline). A build uses no network and reads no clock. Each target is built twice in separate directories, and if the results differ it is refused as `non_reproducible_artifact`. Nothing reaches the output directory until all targets are verified; they are then moved in atomically. Results are cached by content under `.compose/cache`.

## For agents

`python -m techne.compose.mcp` has five tools: `inspect_outline`, `patch_block`, `audit_citations`, `render_preview` and `stage_publication`. Two rules keep an agent from weakening a document unnoticed:

- Removing a citation or changing a factual role needs an `audit_reason`, which is recorded.
- `stage_publication` accepts only the exact bytes that were audited. It does not publish: it writes an effect proposal that a person approves through Praxis.

Tests: `tests/test_compose_schema.py`, `test_compose_citations.py`, `test_compose_build.py` and `test_compose_authoring.py`.
