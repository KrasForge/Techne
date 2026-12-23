# Personal AI harness: architecture and phased roadmap

## 1. Architectural thesis: zero new state authorities

The stack already separates human interface, execution authority, verifiable knowledge, and deterministic machine replay:

- **Modulo** (PostgreSQL + transactional STOMP outbox): human interface across Web, Electron and Android; owner-scoped workspace graph; accountable Blueprints; signed human approval steps.
- **Praxis** (SQLite layout 2 + Workspace + CanonicalDirectory): authority, capability narrowing, budget and wall-limit enforcement, independent verification (`state != outcome.status`), staged external Effects with idempotency receipts, and `praxis.host` mTLS serving.
- **Noesis** (DuckDB single-writer warehouse + 28 specialist MCP servers): cited answers (`noesis-answer-v1`), claim corroboration, offline-verifiable evidence bundles (`noesis verify`), 10 bounded intake modes, and `noesis-memory`.
- **Laplace** (deterministic x86-64 OS kernel + `laplace-mcp` on :1236): whole-machine record/replay (`(epoch, step, instruction)`), hardware watchpoints in reverse, and anti-debug transparency.

**Core rule:** do not build a standalone orchestrator with a fourth session database. Add one stateless, fenced RemoteExecutor worker package (`praxis-harness`) outside Praxis's zero-dependency stdlib core, and close the integration seams between `praxis.host`, Modulo, Noesis and Laplace.

## 2. Target topology and trust boundaries

```text
┌────────────────────────────────────────────────────────────────────────────┐
│ MODULO (Web / Electron / Android) — Human Control Plane                    │
│  • Share-to-Modulo / Blueprints / Chat & Task Launchers                    │
│  • Durable Praxis SSE Consumer (cursor persisted in Postgres + STOMP)      │
│  • Reviewer Inbox (signs Praxis staged Effects & Noesis namespace gates)   │
└───────────────────┬────────────────────────────────────────┬───────────────┘
                    │ mTLS + role-scoped token               │ stdio / HTTP MCP
                    ▼                                        │ (read + draft only)
┌───────────────────────────────────────────────────┐        │
│ PRAXIS + praxis.host — Execution & Commit Kernel  │        │
│  • Issues Capabilities (never carried in Spec)    │        │
│  • ProcessGraph / Evaluators / Budgets            │        │
│  • Validators: Command, NoesisBundle, LaplaceGate │        │
│  • Stages Effects & atomically flips CanonicalDir │        │
└─────────┬───────────────────────────────┬─────────┘        │
          │ Fenced RemoteExecutor (mTLS)  │ Context &        │
          ▼                               │ Verified Publish │
┌─────────────────────────────────────┐   ▼                  │
│ PRAXIS-HARNESS (Fenced Worker)      │ ┌────────────────────────────────────┐
│  • Linux container + Bubblewrap     │ │ NOESIS — Evidence & Memory Engine  │
│  • Raw HTTP/SSE LLM streams         │ │  • Default Gateway (:8100/mcp)     │
│    (advertises cancel + checkpoint) │◄┤  • noesis-catalog + 28 MCP servers │
│  • Cache-frozen prefix + 9 tools    │ │  • Portable Evidence Bundles       │
│  • Authority-filtered MCP MetaBridge├─┼─►• noesis-memory & Intake Modes    │
└─────────────────┬───────────────────┘ └────────────────────────────────────┘
                  │ On native crash / binary analysis (capability-gated)
                  ▼
┌────────────────────────────────────────────────────────────────────────────┐
│ LAPLACE (QEMU KVM/TCG + laplace-mcp :1236) — Deterministic Time-Travel     │
│  • Records failing binary/test to disk image; stops on fault/assertion     │
│  • Serves watch_last_write, reverse_stepi, verify_replay to HarnessWorker  │
└────────────────────────────────────────────────────────────────────────────┘
```

## 3. Key mechanisms

### 3.1 praxis-harness: cancel, isolation and the KV cache

Praxis's built-in `ClaudeExecutor` and `DeepSeekExecutor` advertise no cancellation or checkpoints, so the kernel rejects any ProcessSpec with a wall-clock timeout. `isolated_worker=True` is only a host assertion.

- **Physical confinement:** praxis-harness runs in an unprivileged container/namespace and spawns local tool commands inside Bubblewrap (`bwrap`). That turns `isolated_worker=True` into a physical guarantee and keeps model SDKs and transports out of Praxis's stdlib-only core.
- **Hard cancellation and fencing:** driving LLM APIs (Anthropic, OpenAI, Gemini, DeepSeek, local vLLM/llama.cpp) over raw streaming HTTP allows an immediate stream abort plus SIGKILL of active `bwrap` children when Praxis cancels a run or revokes a worker fence.
- **Prompt-cache invariance:** the system prompt and the 9 primitive tool schemas stay byte-identical for the whole run. Plan recitations, capability discoveries and `SKILL.md` runbooks are appended to the message tail only.

The 9 fixed primitives:

| Tool | Purpose |
| --- | --- |
| `workspace_exec` | Run an argv/command inside Bubblewrap over the staging Workspace. |
| `workspace_fs` | Read, patch or hash files inside the staging Workspace. |
| `read_artifact_slice` | Read any part of a result over 2 KiB by line or byte range. |
| `noesis_gateway` | Everyday Noesis tools (ask, search, claims, coverage, memory). |
| `discover_capabilities` | Query `noesis-catalog`, `modulo_mcp`, `laplace-mcp` and audit-core, filtered by the active Praxis Authority token. |
| `invoke_capability` | Call any authorized MCP tool; outputs over 2 KiB spill to content-addressed Workspace files and return `{path, sha256, bytes, preview}`. |
| `attach_evidence` | Bind exact Noesis citation locators and bundle paths into `ProcessResult.claims` and `ProcessResult.evidence`. |
| `stage_effect` | Register external writes (git push, Modulo canonical note mutation, message send) as Praxis Effects with idempotency keys. |
| `delegate_subprocess` | Submit a child Praxis ProcessSpec with strictly narrowed Capability scopes (disposable subagent context). |

### 3.2 Machine-checked epistemic and code commit gates

- **Code tasks:** the Praxis Contract requires a clean `mise run check` / pytest / mypy on a disposable snapshot copy before CanonicalDirectory moves.
- **Research and memory tasks:** `NoesisBundleValidator` runs offline `noesis verify` on exported `answer.bundle.json` artifacts and rejects runs whose factual claims are uncited or silently degraded. Only verified runs trigger `praxis/knowledge/` publication into `noesis-memory`.
- **Systems / native bug tasks:** `LaplaceReplayValidator` boots crashing x86-64 Linux ELF targets under `tools/laplace-run`, attaches `laplace-mcp`, lets the worker find the clobbering store with `watch_last_write`, and verifies that the patched binary replays cleanly with zero epoch divergence.

## 4. Phased roadmap

Each phase has a tracking issue here that links the work in every repository.

### Phase 0: production control-plane weld (praxis.host + Noesis + Modulo)

Goal: replace FakeExecutor fixtures with live mTLS service-to-service wiring on the deployment host.

- Configure `host.toml` in `praxis.host` with role-scoped client digests for Modulo and worker fences.
- Run `noesis serve` (:8100/mcp) with `NOESIS_MCP_TRANSPORT=http` and fail-closed bearer tokens.
- Verify end-to-end submission of a `LocalProcessExecutor` job from Modulo through `praxis.host` with live event streaming.

**Exit gate:** `python -m praxis.host check --config host.toml` and Modulo's Praxis host integration test pass against a real Bubblewrap local executor.

### Phase 1: praxis-harness fenced worker and 8-tool meta-bridge

Goal: the universal agent loop with real cancellation, wall limits, prompt-cache telemetry and progressive MCP discovery.

- Implement Praxis's RemoteExecutor wire protocol (registration, heartbeats, fencing, event streaming, cancel, checkpoint).
- Raw streaming model drivers (Anthropic, OpenAI-compatible, Gemini, DeepSeek) with frozen prefix hashing and cache-hit metrics.
- Authority-filtered MCP meta-bridge over `noesis-catalog`, `modulo_mcp` and audit-core, spilling tool payloads over 2 KiB into the staging Workspace.

**Exit gate:** a multi-turn agent ProcessSpec with a 60 s wall limit can be cancelled mid-stream within 250 ms, leaves CanonicalDirectory untouched on abort, and keeps a >85% prompt-cache read ratio across a 15-turn coding/research trajectory.

### Phase 2: epistemic and multi-candidate verification (Praxis ↔ Noesis)

Goal: refuse to publish hallucinated research or polluted agent memory.

- `NoesisBundleValidator` in Praxis validates `noesis-answer-v1` evidence plans and portable `.bundle.json` outputs offline.
- `praxis.host` publication triggers commit verified ProcessResult claims/artifacts into `noesis-memory` with temporal provenance (`valid_from`, `superseded_by`, `process_id` receipt).
- Multi-model tournament ProcessGraph templates scored by `praxis/evaluators/`.

**Exit gate:** an agent run that exits 0 with an uncited claim ends with `state=failed`, `outcome.status=completed`, `verification.approved=False` and writes zero rows to `noesis-memory`.

### Phase 3: human-in-the-loop daily OS (Modulo hardening and ambient capture)

Goal: Web, Electron and Android as a low-friction daily cockpit.

- Persist Praxis SSE cursors in Modulo's PostgreSQL database atomically alongside the STOMP transactional outbox.
- Route staged Praxis Effects into Modulo's Reviewer Inbox, so human-signed approvals release idempotent Praxis Effects and archive portable evidence bundles.
- "Ambient Drop" Blueprint: Android share-to-Modulo (link, voice note, thought) → Noesis intake mode / Praxis background triage → staged one-tap actions in the Reviewer Inbox.

**Exit gate:** kill the Modulo backend mid-stream during a Praxis run, restart it, and verify zero lost or duplicated STOMP events and an end-to-end signed approval of a staged Effect from Electron/Android.

### Phase 4: deterministic time-travel loop (Laplace specialist integration)

Goal: autonomous root-cause debugging of native Linux x86-64 binaries and security samples.

- A headless QEMU/KVM wrapper around `tools/laplace-run` and `tools/laplace-mcp`, usable by praxis-harness when granted the Executor/Laplace capability.
- The `SKILL.md` playbook and `LaplaceReplayValidator` for autonomous backward-watchpoint debugging (`watch_last_write` → `reverse_stepi` → patch → `verify_replay`).

**Exit gate:** praxis-harness diagnoses `user/laplace/heisenbug.c` (and a seeded pthreads race) in at most 8 tool calls, patches the off-by-one write, and commits the verified fix to CanonicalDirectory.

`tests/test_phase4_gate.py` runs this gate in CI with a scripted model that takes every step from the tools' answers. It shows that the tools, the grant, the check and the publication work together. Whether a real model needs at most 8 calls is not measured yet.
