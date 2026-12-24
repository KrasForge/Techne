---
type: Concept
title: "Large results"
description: "How results over 2 KiB are stored as artifacts, previewed, read in slices, and pruned."
tags: [artifacts, context, spill, skeleton]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:35:58.704Z
sources:
  - id: openwiki-source-5d3eb2022bb994e6df714457
    resource: repo://src/praxis_harness/executor.py
  - id: openwiki-source-c033ee6dc434e16b1dd6835c
    resource: repo://src/praxis_harness/spill.py
generated: { by: "claude-code", at: "2026-12-23T21:35:58.704Z" }
---

# Large results

Everything in the transcript is sent again on every turn. A single 200 KB log would be paid for dozens of times and would crowd out the task. For this reason no tool result takes more than 2 KiB of the transcript, whichever tool it comes from.

## Storing

`spill` returns a small result unchanged. A larger one is written to `.praxis/artifacts/<sha256>.txt` or `.json` in the workspace, and the model gets a `techne.spill-digest-v1` handle that itself stays below 2 KiB:

- the URI `artifact://<sha256>`, path, size and number of lines;
- a summary of what the data is;
- a preview of the beginning, as long as room is left, and at most 400 characters for data.

The summary depends on the content. JSON is described by its keys and types. Tables are described by their columns and number of rows. Logs come with the line numbers of errors, the first error and the last line. Source files are recognised by the file name, and their preview is a *skeleton*: signatures, with bodies replaced by their line counts. Skeletons exist for Python, Rust, C, C++, Java and Solidity, and for files up to 1 MiB.

Artifacts are named by content, so storing the same result twice writes one file. The directory is below `.praxis/`, which Praxis does not publish with the canonical workspace.

## Reading

`read_artifact_slice` takes a URI with an optional range:

- `artifact://<sha256>#lines=10..40`: from line 1, both ends included.
- `artifact://<sha256>#bytes=0..1000`: end not included, adjusted so that no UTF-8 character is cut.

An answer is again limited to 2 KiB. If it stops early, `next` holds the URI of the rest. Line ranges stop at a line end, unless a single line is already too long.

Every read verifies the digest first, because commands in the sandbox can write to the same directory. A changed file gives `artifact_integrity_failed`. A symbolic link is treated as missing.

## Pruning

Praxis refuses workspace bundles over 8 MiB. Before a run hands its workspace over, the harness deletes the oldest artifacts until the rest fits into 4 MiB. This happens before the final digest is computed, so that a resume still matches. After a long run, an old URI in the transcript can therefore answer `artifact_not_found`. Local runs hand nothing over and are not pruned.

## Consequences

- Tools do not need to limit their own output. New tools get the behaviour from the common path in `tools.py`.
- The saved bytes are counted in `techne_spill_bytes_saved_total`.
- [Fan-outs](../capabilities/delegation.md) use the same mechanism with a smaller limit per lane.

Tests: `tests/test_limits_of_context.py`.
