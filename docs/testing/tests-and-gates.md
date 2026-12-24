---
type: Testing
title: "Tests and gates"
description: "How the suite is organised, which tests are opt-in, what CI requires and what the phase gates prove."
tags: [testing, ci, gates]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:46:19.352Z
sources:
  - id: openwiki-source-164e2da859b5277df81c7d94
    resource: repo://.github/workflows/ci.yml
  - id: openwiki-source-f0a6e7dc03522b2682f88655
    resource: repo://tests/conftest.py
  - id: openwiki-source-943fa5040b8a2910dd476c0e
    resource: repo://tests/test_phase1_gate.py
  - id: openwiki-source-d233ce7584c1dc8e7943dd77
    resource: repo://tests/test_phase2_gate.py
  - id: openwiki-source-3a2c983453f11758a363bfdd
    resource: repo://tests/test_phase4_gate.py
generated: { by: "claude-code", at: "2026-12-23T21:46:19.352Z" }
---

# Tests and gates

```sh
uv run pytest -m "not live and not laplace"     # what CI runs on every change
uv run pytest tests/test_ledger.py -k crash     # one area
uv run ruff check . && uv run mypy
```

The tests use real parts where it matters: Bubblewrap, SQLite, sockets, child processes and the pinned Praxis kernel. Models are scripted.

## Opt-in tests

| Marker | Needs | Purpose |
| --- | --- | --- |
| `live` | `PRAXIS_HARNESS_LIVE=1` and a provider key | Cache-hit ratio and profiles with a real model |
| `laplace` | `LAPLACE_DIR` with a built Laplace, QEMU and gdb; KVM to be fast | The Phase 4 gate |

The normal gates script the model. They prove that the harness, the tools and the kernel work together. They do not prove that a real model solves the task.

## Helpers

- `tests/conftest.py`: skips sandbox tests where Bubblewrap does not work, and offers an ASGI transport to connect worker and kernel in one process.
- `tests/sse_server.py`: a provider that streams scripted events.
- `tests/prefix_cache_server.py`: a provider that caches prefixes and reports cached tokens.
- `*_fixtures.py`: data for the planes.

## CI

`.github/workflows/ci.yml` runs on every pull request:

- **`test`** on Python 3.11 and 3.13: ruff, mypy and the suite. A skipped test fails the job. Sandbox tests skip themselves on machines without user namespaces, and CI must not pass because of that.
- **`phase4-gate`**: builds Laplace at a pinned commit and runs the `laplace` tests with KVM.

`image.yml` builds the container image.

## Phase gates

A phase gate is an end-to-end test of a milestone:

- `test_phase1_gate.py`: the kernel cancels a time-limited run in the middle of a stream within 250 ms, and the canonical directory stays untouched.
- `test_phase2_gate.py`: a run that exits with 0 but contains an uncited claim ends unapproved and publishes nothing. The same run with cited evidence is published.
- `test_phase4_gate.py`: an agent finds a native bug in a Laplace recording, repairs the source and publishes. The kernel publishes only after its own `laplace-replay` check has tried the repair.

The Phase 3 gate, in which a person approves a result in the desktop app, is in the Modulo repository.

## Timing

Some tests have real time limits. The most sensitive one, in `test_cancel_and_metrics.py`, requires that a lost lease ends a model stream and a compiler within 250 ms. It has exceeded the limit on busy CI runners. Run it again alone before you conclude that cancelling has become slower, but do not ignore repeated failures.

## Adding tests

Put a test next to its area (`test_<module>.py`). For a new refusal, test the error code and also that nothing happened: no model request, no file, no connection. For new persistent state, add a test that kills the process in the middle.
