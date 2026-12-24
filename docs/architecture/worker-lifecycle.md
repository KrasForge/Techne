---
type: Architecture
title: "Worker lifecycle"
description: "Registration, generations, heartbeats and the lease, the steering route, draining and shutdown of a Techne worker."
tags: [worker, lease, heartbeat, drain, steering]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:35:58.704Z
sources:
  - id: openwiki-source-fdc960a127ff1c424c8a55fa
    resource: repo://src/praxis_harness/worker.py
generated: { by: "claude-code", at: "2026-12-23T21:35:58.704Z" }
---

# Worker lifecycle

`HarnessWorker` in `worker.py` keeps one promise to the kernel: at most one incarnation of a worker acts at a time, and an incarnation that lost contact stops by itself.

## Registration and generations

At start the worker registers with the Praxis registry and receives a *generation*. The number is kept in `generation.json` in `data_dir`. A restarted worker sends it back as `replace_generation`; the kernel then issues a new generation and fences the old one. Losing `data_dir` therefore means losing the ability to take over cleanly, as well as the checkpoints.

The worker also asks which features the kernel supports. A kernel that does not know the question answers 409. The worker treats that as an older kernel and works without the newer features, such as verdict reports.

## Heartbeats and the lease

`heartbeat_seconds` must be shorter than `lease_seconds`; the constructor refuses anything else. Heartbeats carry a sequence number and are sent one at a time, because Praxis refuses sequences that arrive out of order.

| Event | Fence reason |
| --- | --- |
| The registry answers 403 or 409 | `registry_rejected_heartbeat`, at once |
| No renewal for `lease_seconds` | `lease_expired` |
| The same, and the last answer was 421 | `worker_api_moved`: the host now has a separate worker listener |
| The worker stops | `worker_stopped` |

A single failed heartbeat changes nothing while the lease is still valid. Once the [fence](../security/authority-and-fence.md) is revoked it stays revoked: running attempts are aborted, new dispatches are refused, and `serve` exits with status 1 so that a supervisor starts a new incarnation.

## Routes

Praxis's `WorkerApplication` serves the dispatch protocol on `/v1/worker`. `HarnessApplication` wraps it and adds:

- `GET /metrics`: Prometheus text, see [Metrics and cost](../operations/metrics-and-cost.md).
- `POST /v1/worker/steer`: control of a running or paused process, with a body of at most 64 KiB.

A steering request names `process_id`, `generation` and an `action`:

| Action | Field | Effect |
| --- | --- | --- |
| `steer` (default) | `message` | Guidance for the model at the next turn boundary |
| `pause` | | Ends the attempt at the next boundary with a checkpoint |
| `playbook` | `sha256` | Attaches a pinned playbook as a new message |
| `phase` | `phase` | Moves to another phase of the profile |
| `verdict` | `approved` | Records the kernel's verdict for the metrics |

A wrong credential gets 403. An outdated generation, or a worker whose fence is gone, gets 409. Both answers carry `worker_fenced`. Nothing is applied in the middle of a turn: successful answers say `"lands": "next_turn_boundary"`.

## Draining

SIGTERM starts a drain rather than a stop:

1. The worker sends a heartbeat at once that advertises capacity 0. The advertisement gets version 2, because Praxis fences a worker that changes its capabilities under the same version.
2. It keeps renewing the lease and waits up to `drain_seconds` until the kernel has fetched every result.
3. Attempts that still run are paused. They get 15 more seconds to reach a turn boundary.
4. What remains of the time is spent waiting for verdicts, so that the metrics of the last runs are complete.

`drain` returns whether every result was handed over. The supervisor's stop timeout must be longer than `drain_seconds` plus the 15 seconds; see [Deployment](../operations/deployment.md).

## Extending it

New control actions belong in `HarnessWorker.steer` and should land at a turn boundary, through a journaled message. `tests/test_worker.py` covers registration, fencing and steering, and `tests/test_cancel_and_metrics.py` covers cancel latency and the metrics.
