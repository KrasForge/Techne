---
type: Plane
title: "Capture: archive, collectors, extraction and feed"
description: "A write-once archive of raw inputs with exact locators, a privacy boundary, derived text and a feed for Noesis and Modulo."
tags: [capture, archive, privacy, provenance]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:35:58.704Z
sources:
  - id: openwiki-source-fa38fb5c5beeb720b0b1eb32
    resource: repo://src/techne/capture/archive.py
  - id: openwiki-source-5ba62bfeffb60986994211cc
    resource: repo://src/techne/capture/collectors.py
  - id: openwiki-source-b4529afaf6cbedf5ba1d4f91
    resource: repo://src/techne/capture/feed.py
generated: { by: "claude-code", at: "2026-12-23T21:35:58.704Z" }
---

# Capture: archive, collectors, extraction and feed

The capture plane keeps raw material, such as papers, web pages, audio and screenshots, so that any later statement can be traced to exact bytes. It is independent of agent runs, except that an agent may read it through an MCP server.

```text
collectors -> privacy filter -> archive (blobs + journal) -> extraction -> feed / MCP
```

## Archive

`capture/archive.py` stores each file under its SHA-256. A file is written to a temporary place, synced, and then hard-linked into position, which never replaces an existing file. Only then is the capture added to an SQLite journal whose triggers refuse updates and deletes. A crash can therefore leave a file without a journal entry, but never an entry without its file. `techne capture verify --recover` removes such leftovers.

A derived item, such as a paragraph or a transcript segment, needs a `locator.v1` into its parent: a byte range, a box on a PDF page or a span of time. Without one it is refused with `missing_source_locator`. Impossible coordinates are refused when they are written, not when they are read. `techne capture verify` checks every digest and resolves every locator offline.

## Collectors and privacy

All collectors (audio, browser, watched directories, clipboard, screenshots) go through one `Collector`, in this order: filter, scrub, stage, commit. The privacy policy has a pause switch and lists of denied apps, domains and window titles. A denied event never reaches the disk; only a counter with the reason remains.

The policy fails closed. If the file is missing or has an unknown key, nothing is committed (`privacy_policy_unavailable`). `examples/privacy.toml` is the template.

While the archive is unavailable, events wait in a ring buffer with fixed limits for memory and disk. When it is full, the oldest are dropped and counted.

## Extraction

`capture/extract.py` turns PDFs into headings, paragraphs, equations and tables in reading order, and audio into segments. Speech recognition and speaker detection are pluggable and are not included as models. When a stage is missing or unsure, the item is still produced and carries a `degraded_extraction` reason. Consumers must look at that field: a page without a text layer looks like an empty page otherwise. The video branch is only a flag at present; key frames are not extracted.

## Feed and MCP

`capture_poll` returns captures in commit order with a signed cursor, so a client cannot skip ahead with an invented one. Each item names its destination: documents and web pages go to Noesis, and notes, highlights and screenshots to Modulo. `FeedConsumer` stores the cursor after the data, so delivery is at least once and consumers must accept repeats. The HTTP feed requires a bearer token.

`python -m techne.capture.mcp --archive DIR` offers `search_captures`, `get_span` and `extract_clip`, all read-only. Text is checked against the raw file on each call. Connect it as described in [The MCP bridge](../capabilities/mcp-bridge.md).

Tests: `tests/test_capture_archive.py`, `test_capture_collectors.py`, `test_capture_extract.py` and `test_capture_feed.py`.
