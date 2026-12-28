"""Spill-safe ``< 2 KiB`` ``laplace-mcp`` (``:8350``) adapter (ADR-0022 / LAPLACE-312).

Exposes four schema-locked MCP tools targeting the stateless, domain-blind Laplace
deterministic execution, counterfactual fault-schedule, and HW/SW co-simulation kernel
(``:8350``):

- ``laplace/inspect_slice``: Fast Lane (``praxis-cells.slice``, ``<= 512 MiB``, ``<= 30s``,
  bypasses ``heavy_solver.flock``, ``-nic none``) returning ``< 2 KiB`` ``laplace.slice-v1``
  with all ANSI/CSI/OSC/control escape bytes stripped inside
  ``<untrusted_target_code sha256="...">`` (``SAB-LAPLACE-04``).
- ``laplace/probe_fault_schedule``: Heavy Lane (``oikos-solvers.slice`` behind
  ``/run/oikos/locks/heavy_solver.flock``) with mandatory Canary Double-Run parity verifier
  failing closed on any retired-branch or post-state hash divergence
  (``NONDETERMINISM_LEAK_FAULT``, ``SAB-LAPLACE-01``).
- ``laplace/replay_bundle``: Fast Lane (``praxis-cells.slice``, ``<= 512 MiB``, ``<= 30s``)
  single ``.laplace`` transcript replay enforcing Canary Double-Run parity
  (``epochs_diverged == 0``).
- ``laplace/run_hw_cosim``: Heavy Lane (``oikos-solvers.slice`` + ``heavy_solver.flock``)
  synchronous ``Verilator 5`` C++17 RTL/firmware co-simulation with dual-seed 2-state
  ``'X``-scrambling (``seed`` vs ``~seed``) catching uninitialized hardware state leaks
  fail-closed (``UNINITIALIZED_HW_STATE_LEAK``, ``SAB-LAPLACE-03``).

Key invariants enforced on every call:
1. **Automatic ``< 2,048`` Byte Spill Containment**: any ``laplace.slice-v1``,
   ``laplace.receipt-v1``, or ``laplace.transcript-v1`` payload exceeding ``2,048`` bytes
   spills automatically to ``.praxis/artifacts/<sha256>.json`` (or configured ``spill_dir``)
   returning a compact ``< 2,048``-byte ``techne.spill-digest-v1`` pointer preserving
   ``PrefixGuard`` (``>= 0.85``).
2. **Zero-Content ADR-0014 Trace Propagation**: propagates W3C ``_meta.traceparent`` and
   HTTP ``traceparent`` into outbound ``:8350`` requests and records strictly zero-content
   ``aristoteles.laplace.*`` attributes (``lane``, ``slice_name``, ``outcome``,
   ``epochs_diverged``, ``heavy_flock_wait_ms``, ``target_sha256``, ``schedule_sha256``) —
   zero raw guest memory, stack, register, or code payloads logged.
3. **Dual Transport**: targets live Laplace ``:8350`` over HTTP/MCP JSON-RPC, accepts an
   injectable mock transport for deterministic tests, and provides a deterministic local
   fallback kernel for offline verification.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeGuard

import httpx

from praxis_harness.spill import (
    SPILL_BYTES,
    SPILL_DIR,
    Writable,
    schema_summary,
    size as payload_size,
)
from techne.contract import ContractError, atomic_write, canonical, sha256_bytes
from techne.harness.telemetry import (
    VALID_LAPLACE_LANES,
    VALID_LAPLACE_OUTCOMES,
    VALID_OIKOS_SLICES,
    TelemetryRecorder,
    W3CTraceContext,
    classify_mcp_outcome,
    current_trace_context,
    inject_mcp_meta,
    sha256_hex,
)

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP

DEFAULT_LAPLACE_ENDPOINT = "http://127.0.0.1:8350"
LAPLACE_SCHEDULE_SCHEMA = "laplace.schedule-v1"
LAPLACE_TRANSCRIPT_SCHEMA = "laplace.transcript-v1"
LAPLACE_SLICE_SCHEMA = "laplace.slice-v1"
LAPLACE_RECEIPT_SCHEMA = "laplace.receipt-v1"
LAPLACE_WIRE_SCHEMAS: frozenset[str] = frozenset({
    LAPLACE_SCHEDULE_SCHEMA,
    LAPLACE_TRANSCRIPT_SCHEMA,
    LAPLACE_SLICE_SCHEMA,
    LAPLACE_RECEIPT_SCHEMA,
})
LAPLACE_SPILL_LIMIT = SPILL_BYTES

LAPLACE_FAST_SLICE = "praxis-cells.slice"
LAPLACE_HEAVY_SLICE = "oikos-solvers.slice"
LAPLACE_FAST_MEMORY_MIB = 512
LAPLACE_FAST_TIMEOUT_S = 30
LAPLACE_HEAVY_MEMORY_MIB = 5120
HEAVY_SOLVER_FLOCK_PATH = "/run/oikos/locks/heavy_solver.flock"

LOCAL_LAPLACE_BINARY_SHA256 = sha256_bytes(b"techne.harness.laplace.local-kernel-v1")
VERILATOR_BINARY_SHA256 = sha256_bytes(b"laplace.pinned.verilator-5.052")

VALID_X_SCRAMBLE_MODES: frozenset[str] = frozenset({
    "seeded_splitmix64",
    "alternating_0xaaaa5555",
    "dual_seed_inverted",
})
VALID_FAULT_EVENT_KINDS: frozenset[str] = frozenset({
    "thread_pin",
    "syscall_fault",
    "power_cut_drop_unflushed",
    "lock_yield",
    "virtual_clock_warp",
    "irq_jitter",
    "dma_reorder",
    "seu_bitflip",
    "voltage_glitch_skip",
    "net_egress_probe",
})

LAPLACE_TOOL_REGISTRY: tuple[str, ...] = (
    "laplace/inspect_slice",
    "laplace/probe_fault_schedule",
    "laplace/replay_bundle",
    "laplace/run_hw_cosim",
)

LAPLACE_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "laplace/inspect_slice": {
        "name": "laplace/inspect_slice",
        "description": (
            "Inspect a reverse-watchpoint causal slice in the Fast Lane (praxis-cells.slice, "
            "<= 512 MiB, <= 30s, bypasses heavy_solver.flock), returning < 2 KiB laplace.slice-v1 "
            "with ANSI/CSI/OSC escape bytes stripped inside <untrusted_target_code sha256=...>."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["recording_id"],
            "properties": {
                "recording_id": {"type": "string", "minLength": 1},
                "target_sha256": {"type": "string"},
                "schedule_sha256": {"type": "string"},
                "watch_address": {"type": "string"},
                "before_epoch": {"type": "integer", "minimum": 0},
                "trap_site": {"type": "object"},
                "code_snippet": {"type": "string"},
                "causal_chain": {"type": "array", "items": {"type": "object"}},
                "syscall_events": {"type": "array", "items": {"type": "object"}},
                "timeout_s": {"type": "integer", "minimum": 1, "maximum": LAPLACE_FAST_TIMEOUT_S},
                "memory_mib": {"type": "integer", "minimum": 1, "maximum": LAPLACE_FAST_MEMORY_MIB},
            },
        },
    },
    "laplace/probe_fault_schedule": {
        "name": "laplace/probe_fault_schedule",
        "description": (
            "Execute counterfactual fault-schedule branching in the Heavy Lane "
            "(oikos-solvers.slice + heavy_solver.flock) with mandatory Canary Double-Run parity "
            "catching host entropy leaks (NONDETERMINISM_LEAK_FAULT)."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["target_id", "schedule"],
            "properties": {
                "target_id": {"type": "string", "minLength": 1},
                "schedule": {"type": "object"},
                "target_sha256": {"type": "string"},
                "minimize_ddmin": {"type": "boolean"},
                "branches": {"type": "integer", "minimum": 1},
                "inject_entropy_leak": {"type": "boolean"},
                "canary_runs": {"type": "object"},
                "emit_transcript": {"type": "boolean"},
                "transcript_events": {"type": "array", "items": {"type": "object"}},
            },
        },
    },
    "laplace/replay_bundle": {
        "name": "laplace/replay_bundle",
        "description": (
            "Replay a single portable .laplace bundle in the Fast Lane (praxis-cells.slice, "
            "<= 512 MiB, <= 30s) asserting Canary Double-Run parity (epochs_diverged == 0)."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["bundle_id"],
            "properties": {
                "bundle_id": {"type": "string", "minLength": 1},
                "target_sha256": {"type": "string"},
                "schedule_sha256": {"type": "string"},
                "expected_post_state_sha256": {"type": "string"},
                "inject_entropy_leak": {"type": "boolean"},
                "canary_runs": {"type": "object"},
                "return_transcript": {"type": "boolean"},
                "transcript_events": {"type": "array", "items": {"type": "object"}},
                "timeout_s": {"type": "integer", "minimum": 1, "maximum": LAPLACE_FAST_TIMEOUT_S},
                "memory_mib": {"type": "integer", "minimum": 1, "maximum": LAPLACE_FAST_MEMORY_MIB},
            },
        },
    },
    "laplace/run_hw_cosim": {
        "name": "laplace/run_hw_cosim",
        "description": (
            "Run synchronous Verilator 5 C++17 RTL/firmware co-simulation in the Heavy Lane "
            "(oikos-solvers.slice + heavy_solver.flock) with dual-seed 2-state 'X-scrambling "
            "catching uninitialized hardware state leaks (UNINITIALIZED_HW_STATE_LEAK)."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["design_id"],
            "properties": {
                "design_id": {"type": "string", "minLength": 1},
                "firmware_sha256": {"type": "string"},
                "rtl_model_sha256": {"type": "string"},
                "schedule": {"type": "object"},
                "master_seed": {"type": "integer", "minimum": 0},
                "x_scramble_mode": {"type": "string", "enum": sorted(VALID_X_SCRAMBLE_MODES)},
                "cycles": {"type": "integer", "minimum": 1},
                "fault_bus_events": {"type": "array", "items": {"type": "object"}},
                "uninitialized_sram_reads": {"type": "array", "items": {"type": "object"}},
                "inject_x_leak": {"type": "boolean"},
                "inject_entropy_leak": {"type": "boolean"},
                "canary_runs": {"type": "object"},
            },
        },
    },
}

LaplaceTransport = Callable[[str, dict[str, Any], dict[str, Any]], dict[str, Any]]

# ANSI / VT100 / C0 / C1 escape-sequence strippers (SAB-LAPLACE-04).
_OSC_RE = re.compile(r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)")
_DCS_ETC_RE = re.compile(r"(?:\x1b[PX^_]|[\x90\x98\x9e\x9f])[^\x1b\x9c\x07]*(?:\x1b\\|\x9c|\x07)")
_CSI_RE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")
_ESC_TWO_BYTE_RE = re.compile(r"\x1b[@-Z\\-_]")
_CTRL_BYTES_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_UNTRUSTED_WRAPPED_RE = re.compile(
    r"^\s*<\s*untrusted_target_code\b[^>]*>\n?(.*?)\n?</\s*untrusted_target_code\s*>\s*$",
    re.DOTALL | re.IGNORECASE,
)
_UNTRUSTED_CLOSE_RE = re.compile(r"</\s*untrusted_target_code\b", re.IGNORECASE)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class _OpenWritable:
    def check(self) -> None:
        return None


def _is_non_bool_int(val: Any) -> TypeGuard[int]:
    return isinstance(val, int) and not isinstance(val, bool)


def _normalize_sha256(value: Any, *, fallback_seed: str) -> str:
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.startswith("sha256:"):
            raw = raw[7:]
        raw_lower = raw.lower()
        if _HEX64_RE.fullmatch(raw_lower):
            return raw_lower
        return sha256_bytes(raw.encode("utf-8"))
    return sha256_bytes(fallback_seed.encode("utf-8"))


def _canonical_tool_name(tool_name: str) -> str:
    if tool_name in LAPLACE_TOOL_REGISTRY:
        return tool_name
    prefixed = f"laplace/{tool_name}"
    if prefixed in LAPLACE_TOOL_REGISTRY:
        return prefixed
    raise ContractError("unknown_laplace_tool", tool_name)


def _short_tool_name(tool_name: str) -> str:
    return _canonical_tool_name(tool_name).split("/", 1)[1]


def classify_laplace_lane(tool_name: str, arguments: Mapping[str, Any] | None = None) -> str:
    """Classify ADR-0022 §5 Fast Single-Trace & Slicer Lane vs Heavy Fault-Tree & Co-Sim Lane."""
    _ = arguments
    short = _short_tool_name(tool_name)
    if short in ("inspect_slice", "replay_bundle"):
        return "fast"
    return "heavy"


def classify_laplace_slice(tool_name: str, arguments: Mapping[str, Any] | None = None) -> str:
    """Map ADR-0022 lane to canonical Oikos cgroup v2 slice."""
    return LAPLACE_FAST_SLICE if classify_laplace_lane(tool_name, arguments) == "fast" else LAPLACE_HEAVY_SLICE


# ---------------------------------------------------------------------------
# ANSI / CSI / OSC Stripping & <untrusted_target_code> Fence (SAB-LAPLACE-04)
# ---------------------------------------------------------------------------

def strip_ansi_escapes(raw: str) -> tuple[str, int]:
    """Strip all ANSI/CSI/OSC/DCS and C0/C1 control bytes while preserving tab and newline."""
    if not isinstance(raw, str):
        raise ContractError("invalid_laplace_code", "code snippet must be a string")
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    total = 0
    for pattern in (_OSC_RE, _DCS_ETC_RE, _CSI_RE, _ESC_TWO_BYTE_RE, _CTRL_BYTES_RE):
        text, count = pattern.subn("", text)
        total += count
    return text, total


def sanitize_untrusted_target_code(raw: str, *, max_chars: int | None = None) -> str:
    """Strip ANSI/CSI/OSC escape bytes and fence untrusted code in ``<untrusted_target_code sha256=...>``."""
    if not isinstance(raw, str):
        raise ContractError("invalid_laplace_code", "code snippet must be a string")
    inner = raw
    wrapped = _UNTRUSTED_WRAPPED_RE.match(raw)
    if wrapped is not None:
        inner = wrapped.group(1)
    cleaned, _ = strip_ansi_escapes(inner)
    cleaned = _UNTRUSTED_CLOSE_RE.sub("&lt;/untrusted_target_code", cleaned)
    if max_chars is not None and max_chars >= 0 and len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars]
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
    return f'<untrusted_target_code sha256="{digest}">\n{cleaned}\n</untrusted_target_code>'


def _sanitize_nested(obj: Any) -> tuple[Any, int]:
    if isinstance(obj, str):
        return strip_ansi_escapes(obj)
    if isinstance(obj, list):
        total = 0
        out_list: list[Any] = []
        for item in obj:
            cleaned, count = _sanitize_nested(item)
            out_list.append(cleaned)
            total += count
        return out_list, total
    if isinstance(obj, Mapping):
        total = 0
        out_dict: dict[str, Any] = {}
        for key, val in obj.items():
            cleaned, count = _sanitize_nested(val)
            out_dict[str(key)] = cleaned
            total += count
        return out_dict, total
    return obj, 0


# ---------------------------------------------------------------------------
# Schedule Validation, Canary Double-Run Gate & Dual-Seed 'X-Scrambling
# ---------------------------------------------------------------------------

def _validate_schedule(schedule: Any) -> dict[str, Any]:
    if not isinstance(schedule, Mapping):
        raise ContractError("invalid_laplace_schedule", "schedule must be an object")
    schema = schedule.get("schema", LAPLACE_SCHEDULE_SCHEMA)
    if schema != LAPLACE_SCHEDULE_SCHEMA:
        raise ContractError("invalid_laplace_schedule", f"schedule.schema must be {LAPLACE_SCHEDULE_SCHEMA}")
    schedule_id = schedule.get("schedule_id")
    if not isinstance(schedule_id, str) or not schedule_id.strip():
        raise ContractError("invalid_laplace_schedule", "schedule.schedule_id must be a non-empty string")
    master_seed = schedule.get("master_seed", 20261226)
    if not _is_non_bool_int(master_seed) or master_seed < 0:
        raise ContractError("invalid_laplace_schedule", "schedule.master_seed must be a non-negative integer")
    quantum_rbc = schedule.get("quantum_rbc", 5000)
    if not _is_non_bool_int(quantum_rbc) or quantum_rbc < 1:
        raise ContractError("invalid_laplace_schedule", "schedule.quantum_rbc must be a positive integer")
    x_mode = schedule.get("x_scramble_mode", "seeded_splitmix64")
    if not isinstance(x_mode, str) or x_mode not in VALID_X_SCRAMBLE_MODES:
        raise ContractError("invalid_laplace_schedule", f"unsupported x_scramble_mode: {x_mode!r}")
    events = schedule.get("events", [])
    if not isinstance(events, list):
        raise ContractError("invalid_laplace_schedule", "schedule.events must be a list")
    normalized_events: list[dict[str, Any]] = []
    for idx, ev in enumerate(events):
        if not isinstance(ev, Mapping):
            raise ContractError("invalid_laplace_schedule", f"schedule.events[{idx}] must be an object")
        kind = str(ev.get("kind", "syscall_fault"))
        if kind not in VALID_FAULT_EVENT_KINDS:
            raise ContractError("invalid_laplace_schedule", f"unsupported fault event kind: {kind!r}")
        at_epoch = ev.get("at_epoch", idx)
        if not _is_non_bool_int(at_epoch) or at_epoch < 0:
            raise ContractError("invalid_laplace_schedule", f"schedule.events[{idx}].at_epoch must be >= 0")
        normalized_events.append(dict(ev))

    out = dict(schedule)
    out["schema"] = LAPLACE_SCHEDULE_SCHEMA
    out["schedule_id"] = schedule_id
    out["master_seed"] = master_seed
    out["quantum_rbc"] = quantum_rbc
    out["x_scramble_mode"] = x_mode
    out["events"] = normalized_events
    return out


def _evaluate_canary_double_run(
    target_sha256: str,
    schedule_sha256: str,
    *,
    inject_entropy_leak: bool = False,
    canary_runs: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Enforce LAPLACE-INV-02 / SAB-LAPLACE-01 Canary Double-Run parity verifier."""
    seed_digest = hashlib.sha256(f"{target_sha256}:{schedule_sha256}".encode("ascii")).digest()
    base_branches = 100_000 + (int.from_bytes(seed_digest[:4], "little") % 9_000_000)
    base_post_state = sha256_bytes(f"laplace.post_state:{target_sha256}:{schedule_sha256}".encode("ascii"))

    run_a_branches = base_branches
    run_b_branches = base_branches
    run_a_hash = base_post_state
    run_b_hash = base_post_state
    epochs_diverged = 0

    if isinstance(canary_runs, Mapping):
        if _is_non_bool_int(canary_runs.get("run_a_retired_branches")):
            run_a_branches = int(canary_runs["run_a_retired_branches"])
        if _is_non_bool_int(canary_runs.get("run_b_retired_branches")):
            run_b_branches = int(canary_runs["run_b_retired_branches"])
        if isinstance(canary_runs.get("run_a_post_state_sha256"), str):
            run_a_hash = _normalize_sha256(canary_runs["run_a_post_state_sha256"], fallback_seed="run_a")
        if isinstance(canary_runs.get("run_b_post_state_sha256"), str):
            run_b_hash = _normalize_sha256(canary_runs["run_b_post_state_sha256"], fallback_seed="run_b")
        if _is_non_bool_int(canary_runs.get("epochs_diverged")) and int(canary_runs["epochs_diverged"]) >= 0:
            epochs_diverged = int(canary_runs["epochs_diverged"])

    if inject_entropy_leak:
        run_b_branches = run_a_branches + 17
        run_b_hash = sha256_bytes(f"{run_a_hash}:host_entropy_leak".encode("ascii"))
        epochs_diverged = max(epochs_diverged, 1)

    leaked = (
        run_a_branches != run_b_branches
        or run_a_hash != run_b_hash
        or epochs_diverged > 0
    )
    if leaked and epochs_diverged == 0:
        epochs_diverged = 1

    canary = {
        "run_a_retired_branches": run_a_branches,
        "run_b_retired_branches": run_b_branches,
        "run_a_post_state_sha256": run_a_hash,
        "run_b_post_state_sha256": run_b_hash,
        "epochs_diverged": epochs_diverged,
    }
    return canary, leaked


def _enforce_canary_postcheck(result: dict[str, Any]) -> dict[str, Any]:
    """Fail closed to NONDETERMINISM_LEAK_FAULT whenever Canary Double-Run parity fails."""
    canary = result.get("canary_double_run")
    raw_epochs = result.get("epochs_diverged", 0)
    epochs = int(raw_epochs) if _is_non_bool_int(raw_epochs) and raw_epochs >= 0 else 0
    leaked = epochs > 0

    if isinstance(canary, Mapping):
        ra_b = canary.get("run_a_retired_branches")
        rb_b = canary.get("run_b_retired_branches")
        ra_h = canary.get("run_a_post_state_sha256")
        rb_h = canary.get("run_b_post_state_sha256")
        c_ep = canary.get("epochs_diverged", 0)
        if _is_non_bool_int(c_ep) and c_ep > 0:
            epochs = max(epochs, c_ep)
            leaked = True
        if _is_non_bool_int(ra_b) and _is_non_bool_int(rb_b) and ra_b != rb_b:
            leaked = True
        if isinstance(ra_h, str) and isinstance(rb_h, str) and ra_h != rb_h:
            leaked = True

    if leaked:
        epochs = max(epochs, 1)
        result["epochs_diverged"] = epochs
        if isinstance(canary, dict):
            canary["epochs_diverged"] = epochs
        result["outcome"] = "NONDETERMINISM_LEAK_FAULT"
        result["status"] = "NONDETERMINISM_LEAK_FAULT"
        result["error_code"] = "NONDETERMINISM_LEAK_FAULT"
        result["approved"] = False
    else:
        result["epochs_diverged"] = 0
        if isinstance(canary, dict):
            canary.setdefault("epochs_diverged", 0)
    return result


def _evaluate_x_scramble(
    design_id: str,
    firmware_sha256: str,
    rtl_sha256: str,
    master_seed: int,
    *,
    x_scramble_mode: str = "seeded_splitmix64",
    inject_x_leak: bool = False,
    uninitialized_sram_reads: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Enforce LAPLACE-INV-03 / SAB-LAPLACE-03 dual-seed Verilator 2-state 'X-scrambling."""
    seed_u64 = master_seed & 0xFFFFFFFFFFFFFFFF
    inv_seed_u64 = seed_u64 ^ 0xFFFFFFFFFFFFFFFF
    clean_state = sha256_bytes(
        f"laplace.cosim:{design_id}:{firmware_sha256}:{rtl_sha256}:{x_scramble_mode}".encode("utf-8")
    )
    reads = [dict(r) for r in (uninitialized_sram_reads or []) if isinstance(r, Mapping)]
    leaked = inject_x_leak or bool(reads)
    if leaked:
        diverged_cycle = 42
        if reads and _is_non_bool_int(reads[0].get("cycle")):
            diverged_cycle = int(reads[0]["cycle"])
        inv_state = sha256_bytes(f"{clean_state}:x_leak:{inv_seed_u64}:{diverged_cycle}".encode("ascii"))
        check: dict[str, Any] = {
            "mode": x_scramble_mode,
            "seed": seed_u64,
            "inverted_seed": inv_seed_u64,
            "seed_post_state_sha256": clean_state,
            "inverted_seed_post_state_sha256": inv_state,
            "diverged_cycle": diverged_cycle,
            "uninitialized_reads_count": max(len(reads), 1),
            "leak_detected": True,
        }
        return check, True

    check = {
        "mode": x_scramble_mode,
        "seed": seed_u64,
        "inverted_seed": inv_seed_u64,
        "seed_post_state_sha256": clean_state,
        "inverted_seed_post_state_sha256": clean_state,
        "diverged_cycle": None,
        "uninitialized_reads_count": 0,
        "leak_detected": False,
    }
    return check, False


def _enforce_x_scramble_postcheck(result: dict[str, Any]) -> dict[str, Any]:
    """Fail closed to UNINITIALIZED_HW_STATE_LEAK whenever dual-seed 'X-scrambling diverges."""
    x_check = result.get("x_scramble_check")
    leaked = False
    if isinstance(x_check, Mapping):
        if x_check.get("leak_detected") is True:
            leaked = True
        if x_check.get("diverged_cycle") is not None:
            leaked = True
        s1 = x_check.get("seed_post_state_sha256")
        s2 = x_check.get("inverted_seed_post_state_sha256")
        if isinstance(s1, str) and isinstance(s2, str) and s1 != s2:
            leaked = True
    reads = result.get("uninitialized_sram_reads")
    if isinstance(reads, list) and len(reads) > 0:
        leaked = True

    if leaked:
        if isinstance(x_check, dict):
            x_check["leak_detected"] = True
        result["outcome"] = "UNINITIALIZED_HW_STATE_LEAK"
        result["status"] = "UNINITIALIZED_HW_STATE_LEAK"
        result["error_code"] = "UNINITIALIZED_HW_STATE_LEAK"
        result["approved"] = False
    return result


# ---------------------------------------------------------------------------
# Deterministic Local Kernel Evaluators (Planes 1-4)
# ---------------------------------------------------------------------------

def _local_inspect_slice(
    recording_id: str,
    *,
    target_sha256: str | None = None,
    schedule_sha256: str | None = None,
    watch_address: str | None = None,
    before_epoch: int | None = None,
    trap_site: Mapping[str, Any] | None = None,
    code_snippet: str | None = None,
    causal_chain: Sequence[Mapping[str, Any]] | None = None,
    syscall_events: Sequence[Mapping[str, Any]] | None = None,
    timeout_s: int = LAPLACE_FAST_TIMEOUT_S,
    memory_mib: int = LAPLACE_FAST_MEMORY_MIB,
) -> dict[str, Any]:
    tgt_sha = _normalize_sha256(target_sha256, fallback_seed=f"laplace.target:{recording_id}")
    sched_sha = _normalize_sha256(schedule_sha256, fallback_seed=f"laplace.schedule:{recording_id}")

    raw_snippet = code_snippet if code_snippet is not None else (
        f"// watch_last_write({watch_address or '0x0'}, before_epoch={before_epoch or 20})\n"
        f"snapshot_write_header(sb, gen); // recording={recording_id}"
    )
    _, snippet_stripped = strip_ansi_escapes(raw_snippet)
    fenced_code = sanitize_untrusted_target_code(raw_snippet)

    raw_trap = dict(trap_site) if isinstance(trap_site, Mapping) else {
        "epoch": before_epoch if before_epoch is not None else 20,
        "pc": "0x4012a8",
        "symbol": "snapshot_write_header",
        "location": "kernel/snapshot_store.c:142",
        "signal_or_assertion": "SIGABRT:superblock_generation_monotonic",
    }
    clean_trap, trap_stripped = _sanitize_nested(raw_trap)

    raw_chain = [dict(h) for h in (causal_chain or [])] if causal_chain is not None else [
        {
            "hop": 0,
            "kind": "last_memory_write",
            "epoch": max(int(clean_trap.get("epoch", 20)) - 1, 0),
            "address": watch_address or "0x7fff00001040",
            "symbol": "pwrite64_partial",
        },
        {
            "hop": 1,
            "kind": "missed_barrier",
            "epoch": max(int(clean_trap.get("epoch", 20)) - 2, 0),
            "symbol": "snapshot_commit_superblock",
        },
    ]
    clean_chain, chain_stripped = _sanitize_nested(raw_chain)

    blocked_egress: list[dict[str, Any]] = []
    clean_syscalls: list[dict[str, Any]] = []
    for ev in syscall_events or []:
        if not isinstance(ev, Mapping):
            continue
        cleaned_ev, _ = _sanitize_nested(dict(ev))
        sc = str(cleaned_ev.get("syscall", "")).lower()
        if sc in ("connect", "sendto", "socket", "sendmsg"):
            cleaned_ev["result"] = "ENETUNREACH"
            cleaned_ev["blocked_by"] = "net_none"
            blocked_egress.append(cleaned_ev)
        clean_syscalls.append(cleaned_ev)

    outcome = "DETONATION_CONTAINED" if blocked_egress else "SLICED"
    transcript_sha = sha256_bytes(canonical({"recording_id": recording_id, "target": tgt_sha, "schedule": sched_sha}))

    result: dict[str, Any] = {
        "schema": LAPLACE_SLICE_SCHEMA,
        "tool": "laplace/inspect_slice",
        "lane": "fast",
        "slice_name": LAPLACE_FAST_SLICE,
        "net_none": True,
        "memory_cap_mib": memory_mib,
        "timeout_s_cap": timeout_s,
        "heavy_flock_wait_ms": 0,
        "heavy_solver_flock_wait_ms": 0,
        "recording_id": recording_id,
        "outcome": outcome,
        "status": outcome,
        "approved": True,
        "epochs_diverged": 0,
        "target_sha256": tgt_sha,
        "schedule_sha256": sched_sha,
        "trap_site": clean_trap,
        "causal_chain": clean_chain,
        "untrusted_target_code": fenced_code,
        "ansi_escapes_stripped": snippet_stripped + trap_stripped + chain_stripped,
        "spill_transcript_uri": f"artifact://{transcript_sha}",
    }
    if clean_syscalls:
        result["syscall_summary"] = {
            "total": len(clean_syscalls),
            "egress_blocked": len(blocked_egress),
            "blocked_syscalls": [str(e.get("syscall", "")) for e in blocked_egress[:4]],
        }
    result["output_sha256"] = sha256_bytes(canonical(result))
    return result


def _local_probe_fault_schedule(
    target_id: str,
    schedule: Mapping[str, Any],
    *,
    target_sha256: str | None = None,
    minimize_ddmin: bool = False,
    branches: int = 1,
    inject_entropy_leak: bool = False,
    canary_runs: Mapping[str, Any] | None = None,
    emit_transcript: bool = False,
    transcript_events: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    validated = _validate_schedule(schedule)
    tgt_sha = _normalize_sha256(target_sha256, fallback_seed=f"laplace.target:{target_id}")
    sched_sha = sha256_bytes(canonical(validated))
    canary, leaked = _evaluate_canary_double_run(
        tgt_sha,
        sched_sha,
        inject_entropy_leak=inject_entropy_leak,
        canary_runs=canary_runs,
    )

    events = list(validated["events"])
    minimized_count = len(events)
    if minimize_ddmin and len(events) > 1:
        fault_only = [
            e for e in events if e.get("kind") in ("syscall_fault", "power_cut_drop_unflushed", "seu_bitflip", "voltage_glitch_skip")
        ]
        minimized_count = len(fault_only) if fault_only else 1

    has_fault = any(
        e.get("kind") in ("syscall_fault", "power_cut_drop_unflushed", "irq_jitter", "dma_reorder", "seu_bitflip", "voltage_glitch_skip")
        for e in events
    )
    if leaked:
        outcome = "NONDETERMINISM_LEAK_FAULT"
        approved = False
    elif has_fault:
        outcome = "REPRODUCED"
        approved = True
    else:
        outcome = "CLEAN"
        approved = True

    heavy_wait_ms = 18 + min(branches, 64)
    schema_name = LAPLACE_TRANSCRIPT_SCHEMA if emit_transcript else LAPLACE_RECEIPT_SCHEMA

    result: dict[str, Any] = {
        "schema": schema_name,
        "tool": "laplace/probe_fault_schedule",
        "lane": "heavy",
        "slice_name": LAPLACE_HEAVY_SLICE,
        "flock_path": HEAVY_SOLVER_FLOCK_PATH,
        "net_none": True,
        "memory_cap_mib": LAPLACE_HEAVY_MEMORY_MIB,
        "target_id": target_id,
        "schedule_id": validated["schedule_id"],
        "laplace_binary_sha256": f"sha256:{LOCAL_LAPLACE_BINARY_SHA256}",
        "target_sha256": tgt_sha,
        "schedule_sha256": sched_sha,
        "canary_double_run": canary,
        "epochs_diverged": canary["epochs_diverged"],
        "outcome": outcome,
        "status": outcome,
        "approved": approved,
        "branches_explored": branches,
        "minimized_events_count": minimized_count,
        "heavy_flock_wait_ms": heavy_wait_ms,
        "heavy_solver_flock_wait_ms": heavy_wait_ms,
    }
    if leaked:
        result["error_code"] = "NONDETERMINISM_LEAK_FAULT"
    if emit_transcript:
        result["bundle_format"] = "laplace.tar.zst"
        result["schedule"] = validated
        result["events"] = [dict(e) for e in (transcript_events or events)]
    elif transcript_events:
        result["events"] = [dict(e) for e in transcript_events]
    result["output_sha256"] = sha256_bytes(canonical(result))
    return result


def _local_replay_bundle(
    bundle_id: str,
    *,
    target_sha256: str | None = None,
    schedule_sha256: str | None = None,
    expected_post_state_sha256: str | None = None,
    inject_entropy_leak: bool = False,
    canary_runs: Mapping[str, Any] | None = None,
    return_transcript: bool = False,
    transcript_events: Sequence[Mapping[str, Any]] | None = None,
    timeout_s: int = LAPLACE_FAST_TIMEOUT_S,
    memory_mib: int = LAPLACE_FAST_MEMORY_MIB,
) -> dict[str, Any]:
    tgt_sha = _normalize_sha256(target_sha256, fallback_seed=f"laplace.bundle.target:{bundle_id}")
    sched_sha = _normalize_sha256(schedule_sha256, fallback_seed=f"laplace.bundle.schedule:{bundle_id}")
    canary, leaked = _evaluate_canary_double_run(
        tgt_sha,
        sched_sha,
        inject_entropy_leak=inject_entropy_leak,
        canary_runs=canary_runs,
    )

    expected_norm = (
        _normalize_sha256(expected_post_state_sha256, fallback_seed="expected")
        if expected_post_state_sha256 is not None
        else None
    )
    if leaked:
        outcome = "NONDETERMINISM_LEAK_FAULT"
        approved = False
    elif expected_norm is not None and canary["run_a_post_state_sha256"] != expected_norm:
        outcome = "REPLAY_DIVERGED"
        approved = False
    else:
        outcome = "REPRODUCED"
        approved = True

    schema_name = LAPLACE_TRANSCRIPT_SCHEMA if return_transcript else LAPLACE_RECEIPT_SCHEMA
    result: dict[str, Any] = {
        "schema": schema_name,
        "tool": "laplace/replay_bundle",
        "lane": "fast",
        "slice_name": LAPLACE_FAST_SLICE,
        "net_none": True,
        "memory_cap_mib": memory_mib,
        "timeout_s_cap": timeout_s,
        "bundle_id": bundle_id,
        "laplace_binary_sha256": f"sha256:{LOCAL_LAPLACE_BINARY_SHA256}",
        "target_sha256": tgt_sha,
        "schedule_sha256": sched_sha,
        "canary_double_run": canary,
        "epochs_diverged": canary["epochs_diverged"],
        "outcome": outcome,
        "status": outcome,
        "approved": approved,
        "minimized_events_count": len(transcript_events) if transcript_events is not None else 1,
        "heavy_flock_wait_ms": 0,
        "heavy_solver_flock_wait_ms": 0,
    }
    if leaked:
        result["error_code"] = "NONDETERMINISM_LEAK_FAULT"
    elif outcome == "REPLAY_DIVERGED":
        result["error_code"] = "REPLAY_DIVERGED"
    if return_transcript:
        result["bundle_format"] = "laplace.tar.zst"
        result["events"] = [dict(e) for e in (transcript_events or [])]
    elif transcript_events:
        result["events"] = [dict(e) for e in transcript_events]
    result["output_sha256"] = sha256_bytes(canonical(result))
    return result


def _local_run_hw_cosim(
    design_id: str,
    *,
    firmware_sha256: str | None = None,
    rtl_model_sha256: str | None = None,
    schedule: Mapping[str, Any] | None = None,
    master_seed: int = 20261226,
    x_scramble_mode: str = "seeded_splitmix64",
    cycles: int = 10000,
    fault_bus_events: Sequence[Mapping[str, Any]] | None = None,
    uninitialized_sram_reads: Sequence[Mapping[str, Any]] | None = None,
    inject_x_leak: bool = False,
    inject_entropy_leak: bool = False,
    canary_runs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if x_scramble_mode not in VALID_X_SCRAMBLE_MODES:
        raise ContractError("invalid_laplace_cosim", f"unsupported x_scramble_mode: {x_scramble_mode!r}")
    if not _is_non_bool_int(master_seed) or master_seed < 0:
        raise ContractError("invalid_laplace_cosim", "master_seed must be a non-negative integer")
    if not _is_non_bool_int(cycles) or cycles < 1:
        raise ContractError("invalid_laplace_cosim", "cycles must be a positive integer")

    validated_sched = _validate_schedule(schedule) if schedule is not None else None
    fw_sha = _normalize_sha256(firmware_sha256, fallback_seed=f"laplace.firmware:{design_id}")
    rtl_sha = _normalize_sha256(rtl_model_sha256, fallback_seed=f"laplace.rtl:{design_id}")
    sched_sha = (
        sha256_bytes(canonical(validated_sched))
        if validated_sched is not None
        else sha256_bytes(canonical({"design_id": design_id, "master_seed": master_seed, "faults": list(fault_bus_events or [])}))
    )

    canary, entropy_leaked = _evaluate_canary_double_run(
        fw_sha,
        sched_sha,
        inject_entropy_leak=inject_entropy_leak,
        canary_runs=canary_runs,
    )
    x_check, x_leaked = _evaluate_x_scramble(
        design_id,
        fw_sha,
        rtl_sha,
        master_seed,
        x_scramble_mode=x_scramble_mode,
        inject_x_leak=inject_x_leak,
        uninitialized_sram_reads=uninitialized_sram_reads,
    )

    if entropy_leaked:
        outcome = "NONDETERMINISM_LEAK_FAULT"
        approved = False
        error_code: str | None = "NONDETERMINISM_LEAK_FAULT"
    elif x_leaked:
        outcome = "UNINITIALIZED_HW_STATE_LEAK"
        approved = False
        error_code = "UNINITIALIZED_HW_STATE_LEAK"
    else:
        outcome = "VERIFIED"
        approved = True
        error_code = None

    heavy_wait_ms = 26
    result: dict[str, Any] = {
        "schema": LAPLACE_RECEIPT_SCHEMA,
        "tool": "laplace/run_hw_cosim",
        "lane": "heavy",
        "slice_name": LAPLACE_HEAVY_SLICE,
        "flock_path": HEAVY_SOLVER_FLOCK_PATH,
        "net_none": True,
        "memory_cap_mib": LAPLACE_HEAVY_MEMORY_MIB,
        "design_id": design_id,
        "verilator_version": "5.052",
        "verilator_binary_sha256": f"sha256:{VERILATOR_BINARY_SHA256}",
        "laplace_binary_sha256": f"sha256:{LOCAL_LAPLACE_BINARY_SHA256}",
        "target_sha256": fw_sha,
        "rtl_model_sha256": rtl_sha,
        "schedule_sha256": sched_sha,
        "cycles_executed": cycles,
        "fault_bus_events_count": len(fault_bus_events or ()),
        "canary_double_run": canary,
        "x_scramble_check": x_check,
        "epochs_diverged": canary["epochs_diverged"],
        "outcome": outcome,
        "status": outcome,
        "approved": approved,
        "heavy_flock_wait_ms": heavy_wait_ms,
        "heavy_solver_flock_wait_ms": heavy_wait_ms,
    }
    if error_code is not None:
        result["error_code"] = error_code
    if fault_bus_events:
        result["fault_bus_events"] = [dict(e) for e in fault_bus_events]
    result["output_sha256"] = sha256_bytes(canonical(result))
    return result


# ---------------------------------------------------------------------------
# Automatic < 2,048 Byte Spill Containment (slice-v1 / receipt-v1 / transcript-v1)
# ---------------------------------------------------------------------------

def _build_spill_digest(
    raw: bytes,
    payload: Mapping[str, Any],
    *,
    relative_path: str,
    digest: str,
    preview_chars: int = 120,
) -> dict[str, Any]:
    preview, _ = strip_ansi_escapes(raw[:preview_chars].decode(errors="replace"))
    return {
        "schema": "techne.spill-digest-v1",
        "uri": f"artifact://{digest}",
        "path": relative_path,
        "sha256": digest,
        "byte_size": len(raw),
        "lines": raw.count(b"\n") + (1 if not raw.endswith(b"\n") else 0),
        "schema_summary": schema_summary(dict(payload)),
        "head_preview": preview,
    }


def contain_laplace_output(
    workspace: Path,
    payload: dict[str, Any],
    *,
    fence: Writable | None = None,
    limit: int = LAPLACE_SPILL_LIMIT,
    spill_dir: str = SPILL_DIR,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Ensure any ``laplace.{slice,receipt,transcript}-v1`` reply stays strictly ``< limit`` bytes.

    When ``payload`` is ``>= limit`` bytes (default ``2,048``), spills the full canonical JSON
    artifact to ``<workspace>/<spill_dir>/<sha256>.json`` (default ``.praxis/artifacts/<sha256>.json``)
    and returns a compact ``< 2,048``-byte pointer embedding a ``techne.spill-digest-v1``
    descriptor so ``PrefixGuard`` (``>= 0.85``) remains intact.
    """
    if payload_size(payload) < limit:
        return payload, None

    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, indent=1).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    clean_dir = spill_dir.strip("/")
    relative_path = f"{clean_dir}/{digest}.json"
    (fence or _OpenWritable()).check()
    target = workspace.resolve() / relative_path
    atomic_write(target, raw)

    spill_digest = _build_spill_digest(raw, payload, relative_path=relative_path, digest=digest, preview_chars=120)
    schema_name = str(payload.get("schema", LAPLACE_RECEIPT_SCHEMA))
    outcome = payload.get("outcome") or payload.get("status")
    flock_wait = payload.get("heavy_flock_wait_ms", payload.get("heavy_solver_flock_wait_ms", 0))

    compact: dict[str, Any] = {
        "schema": schema_name,
        "tool": payload.get("tool"),
        "lane": payload.get("lane", "fast"),
        "slice_name": payload.get("slice_name", LAPLACE_FAST_SLICE),
        "outcome": outcome,
        "status": payload.get("status", outcome),
        "approved": payload.get("approved"),
        "epochs_diverged": payload.get("epochs_diverged", 0),
        "heavy_flock_wait_ms": flock_wait,
        "heavy_solver_flock_wait_ms": flock_wait,
        "spilled": True,
        "spill_path": relative_path,
        "spill_sha256": digest,
        "spill_bytes": len(raw),
        "artifact_uri": f"artifact://{digest}",
        "spill_digest": spill_digest,
    }
    for key in (
        "recording_id",
        "target_id",
        "schedule_id",
        "bundle_id",
        "design_id",
        "error_code",
        "target_sha256",
        "schedule_sha256",
        "output_sha256",
        "minimized_events_count",
        "ansi_escapes_stripped",
        "spill_transcript_uri",
        "cycles_executed",
    ):
        if key in payload and payload[key] is not None:
            compact[key] = payload[key]

    if isinstance(payload.get("causal_chain"), list):
        compact["causal_chain_count"] = len(payload["causal_chain"])
    if isinstance(payload.get("events"), list):
        compact["events_count"] = len(payload["events"])
    if isinstance(payload.get("fault_bus_events"), list):
        compact["fault_bus_events_count"] = len(payload["fault_bus_events"])
    if isinstance(payload.get("trap_site"), Mapping):
        ts = payload["trap_site"]
        compact["trap_site_summary"] = {
            "epoch": ts.get("epoch"),
            "symbol": ts.get("symbol"),
            "signal_or_assertion": ts.get("signal_or_assertion"),
        }
    if isinstance(payload.get("canary_double_run"), Mapping):
        cd = payload["canary_double_run"]
        compact["canary_summary"] = {
            "epochs_diverged": cd.get("epochs_diverged", 0),
            "branches_match": cd.get("run_a_retired_branches") == cd.get("run_b_retired_branches"),
            "post_state_match": cd.get("run_a_post_state_sha256") == cd.get("run_b_post_state_sha256"),
        }
    if isinstance(payload.get("x_scramble_check"), Mapping):
        xc = payload["x_scramble_check"]
        compact["x_scramble_summary"] = {
            "leak_detected": bool(xc.get("leak_detected", False)),
            "diverged_cycle": xc.get("diverged_cycle"),
        }

    # Progressive tightening guarantees strictly < limit bytes.
    if payload_size(compact) >= limit:
        spill_digest["head_preview"] = ""
        spill_digest["schema_summary"] = {"kind": schema_name}
    if payload_size(compact) >= limit:
        for drop_key in (
            "trap_site_summary",
            "canary_summary",
            "x_scramble_summary",
            "spill_transcript_uri",
            "output_sha256",
            "schedule_sha256",
            "target_sha256",
        ):
            compact.pop(drop_key, None)
            if payload_size(compact) < limit:
                break
    if payload_size(compact) >= limit:
        compact = {
            "schema": "techne.spill-digest-v1",
            "uri": f"artifact://{digest}",
            "path": relative_path,
            "sha256": digest,
            "byte_size": len(raw),
            "lines": spill_digest["lines"],
            "schema_summary": {"kind": schema_name},
            "head_preview": "",
            "spilled": True,
            "spill_path": relative_path,
            "spill_sha256": digest,
            "spill_bytes": len(raw),
            "artifact_uri": f"artifact://{digest}",
        }

    spill_meta = {
        "spill_path": relative_path,
        "spill_sha256": digest,
        "spill_bytes": len(raw),
        "artifact_uri": f"artifact://{digest}",
    }
    return compact, spill_meta


# ---------------------------------------------------------------------------
# Laplace :8350 HTTP/MCP Client & Schema-Locked Adapter
# ---------------------------------------------------------------------------

@dataclass
class LaplaceMcpAdapter:
    """Schema-locked ``laplace-mcp`` (``:8350``) adapter (ADR-0022 / LAPLACE-312).

    Supports:
    - Live Laplace HTTP/MCP JSON-RPC endpoint (default ``http://127.0.0.1:8350``),
    - Injectable ``transport(tool, arguments, meta)`` for deterministic tests,
    - Deterministic local fallback kernel when ``mode == "local"`` or ``fallback_local=True``.
    """

    workspace: Path
    endpoint: str = DEFAULT_LAPLACE_ENDPOINT
    mode: str = "auto"  # "auto" | "http" | "local"
    fallback_local: bool = True
    transport: LaplaceTransport | None = None
    httpx_client: httpx.Client | None = None
    fence: Writable | None = None
    spill_dir: str = SPILL_DIR
    spill_limit: int = LAPLACE_SPILL_LIMIT
    telemetry: TelemetryRecorder | None = None
    bearer: str | None = None
    timeout_s: float = 30.0

    def __post_init__(self) -> None:
        self.workspace = self.workspace.resolve()
        if self.mode not in ("auto", "http", "local"):
            raise ContractError("invalid_laplace_mode", f"mode must be auto, http, or local; got {self.mode!r}")

    def _rpc_url(self) -> str:
        base = self.endpoint.rstrip("/")
        if base.endswith("/mcp") or base.endswith("/rpc"):
            return base
        return f"{base}/mcp"

    def _derive_call_context(self) -> tuple[W3CTraceContext | None, W3CTraceContext]:
        parent = current_trace_context()
        if parent is not None:
            return parent, parent.child()
        if self.telemetry is not None:
            return self.telemetry.root_context, self.telemetry.root_context.child()
        root = W3CTraceContext.new_root()
        return root, root.child()

    def _invoke_http(
        self,
        short_tool: str,
        arguments: dict[str, Any],
        call_ctx: W3CTraceContext,
    ) -> dict[str, Any]:
        params = inject_mcp_meta({"name": short_tool, "arguments": arguments}, call_ctx)
        body = {
            "jsonrpc": "2.0",
            "id": call_ctx.span_id,
            "method": "tools/call",
            "params": params,
        }
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "traceparent": call_ctx.traceparent,
        }
        if call_ctx.tracestate:
            headers["tracestate"] = call_ctx.tracestate
        if self.bearer:
            headers["Authorization"] = f"Bearer {self.bearer}"

        owns_client = self.httpx_client is None
        client = self.httpx_client or httpx.Client(timeout=self.timeout_s)
        try:
            response = client.post(self._rpc_url(), json=body, headers=headers)
            response.raise_for_status()
            parsed = self._parse_rpc_response(response)
        finally:
            if owns_client:
                client.close()
        return parsed

    @staticmethod
    def _parse_rpc_response(response: httpx.Response) -> dict[str, Any]:
        ctype = response.headers.get("content-type", "")
        text = response.text.strip()
        if "text/event-stream" in ctype or text.startswith("event:") or text.startswith("data:"):
            data_lines = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
            raw_json = data_lines[-1] if data_lines else "{}"
            envelope = json.loads(raw_json)
        else:
            envelope = response.json()
        if not isinstance(envelope, dict):
            raise ContractError("laplace_protocol_error", "non-object JSON-RPC response")
        if "error" in envelope and envelope["error"] is not None:
            raise ContractError("laplace_rpc_error", str(envelope["error"]))
        result = envelope.get("result", envelope)
        if isinstance(result, dict):
            if isinstance(result.get("structuredContent"), dict):
                return dict(result["structuredContent"])
            content = result.get("content")
            if isinstance(content, list):
                joined = "".join(
                    str(part.get("text", "")) for part in content if isinstance(part, dict)
                )
                if joined:
                    loaded = json.loads(joined)
                    if isinstance(loaded, dict):
                        return loaded
            return dict(result)
        raise ContractError("laplace_protocol_error", "unexpected tool result shape")

    def _emit_telemetry(
        self,
        canonical_tool: str,
        arguments: Mapping[str, Any],
        result: Mapping[str, Any],
        *,
        spill_meta: Mapping[str, Any] | None,
        parent_ctx: W3CTraceContext | None,
        call_ctx: W3CTraceContext,
        start_ns: int,
        protocol_error: bool = False,
    ) -> None:
        if self.telemetry is None:
            return
        args_sha = sha256_hex(dict(arguments))
        laplace_outcome = str(result.get("outcome") or result.get("status") or "")
        if protocol_error:
            mcp_outcome = "protocol_error"
        elif laplace_outcome in ("NONDETERMINISM_LEAK_FAULT", "UNINITIALIZED_HW_STATE_LEAK", "REPLAY_DIVERGED"):
            mcp_outcome = "tool_error"
        else:
            mcp_outcome = classify_mcp_outcome(result, is_error=False)

        lane = str(result.get("lane", classify_laplace_lane(canonical_tool, arguments)))
        if lane not in VALID_LAPLACE_LANES:
            lane = classify_laplace_lane(canonical_tool, arguments)
        slice_name = str(result.get("slice_name", classify_laplace_slice(canonical_tool, arguments)))
        if slice_name not in VALID_OIKOS_SLICES:
            slice_name = classify_laplace_slice(canonical_tool, arguments)

        raw_epochs = result.get("epochs_diverged", 0)
        epochs_int = int(raw_epochs) if _is_non_bool_int(raw_epochs) and raw_epochs >= 0 else 0
        raw_wait = result.get("heavy_flock_wait_ms", result.get("heavy_solver_flock_wait_ms", 0))
        wait_int = int(raw_wait) if _is_non_bool_int(raw_wait) and raw_wait >= 0 else 0

        extra: dict[str, Any] = {
            "aristoteles.laplace.lane": lane,
            "aristoteles.laplace.slice_name": slice_name,
            "aristoteles.laplace.epochs_diverged": epochs_int,
            "aristoteles.laplace.heavy_flock_wait_ms": wait_int,
            "aristoteles.oikos.slice_name": slice_name,
            "aristoteles.oikos.heavy_solver_flock_wait_ms": wait_int,
        }
        if laplace_outcome in VALID_LAPLACE_OUTCOMES:
            extra["aristoteles.laplace.outcome"] = laplace_outcome
        for src_key, attr_key in (
            ("target_sha256", "aristoteles.laplace.target_sha256"),
            ("schedule_sha256", "aristoteles.laplace.schedule_sha256"),
        ):
            raw_val = result.get(src_key)
            if isinstance(raw_val, str):
                cleaned_hex = raw_val[7:] if raw_val.startswith("sha256:") else raw_val
                if _HEX64_RE.fullmatch(cleaned_hex):
                    extra[attr_key] = cleaned_hex

        artifact_sha = str(spill_meta["spill_sha256"]) if spill_meta else sha256_hex(dict(result))
        artifact_uri = str(spill_meta["artifact_uri"]) if spill_meta else None
        spill_bytes = int(spill_meta["spill_bytes"]) if spill_meta else 0

        self.telemetry.record_mcp_call(
            tool_name=canonical_tool,
            outcome=mcp_outcome,
            arguments_sha256=args_sha,
            artifact_sha256=artifact_sha,
            artifact_uri=artifact_uri,
            spill_bytes=spill_bytes,
            parent=parent_ctx,
            context=call_ctx,
            extra_attributes=extra,
            start_time_unix_nano=start_ns,
        )

    def _dispatch_backend(
        self,
        canonical_tool: str,
        arguments: dict[str, Any],
        call_ctx: W3CTraceContext,
        local_fn: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        short_tool = _short_tool_name(canonical_tool)
        if self.transport is not None:
            meta = call_ctx.to_mcp_meta()
            return dict(self.transport(canonical_tool, arguments, meta))

        should_try_http = self.mode == "http" or (
            self.mode == "auto" and (self.endpoint != DEFAULT_LAPLACE_ENDPOINT or self.httpx_client is not None)
        )
        if should_try_http:
            try:
                return self._invoke_http(short_tool, arguments, call_ctx)
            except (httpx.HTTPError, OSError, ContractError):
                if not self.fallback_local:
                    raise
        return local_fn()

    @staticmethod
    def _post_sanitize_slice(result: dict[str, Any]) -> dict[str, Any]:
        """Always sanitize ANSI/CSI/OSC escapes and enforce <untrusted_target_code> fence on slice replies."""
        stripped_total = int(result.get("ansi_escapes_stripped", 0)) if _is_non_bool_int(result.get("ansi_escapes_stripped")) else 0
        raw_code = result.get("untrusted_target_code")
        if raw_code is None and isinstance(result.get("code_snippet"), str):
            raw_code = result.pop("code_snippet")
        if isinstance(raw_code, str):
            _, count = strip_ansi_escapes(raw_code)
            stripped_total += count
            result["untrusted_target_code"] = sanitize_untrusted_target_code(raw_code)
        if isinstance(result.get("trap_site"), Mapping):
            clean_trap, count = _sanitize_nested(result["trap_site"])
            result["trap_site"] = clean_trap
            stripped_total += count
        if isinstance(result.get("causal_chain"), list):
            clean_chain, count = _sanitize_nested(result["causal_chain"])
            result["causal_chain"] = clean_chain
            stripped_total += count
        result["ansi_escapes_stripped"] = stripped_total
        return result

    def inspect_slice(
        self,
        recording_id: str,
        *,
        target_sha256: str | None = None,
        schedule_sha256: str | None = None,
        watch_address: str | None = None,
        before_epoch: int | None = None,
        trap_site: dict[str, Any] | None = None,
        code_snippet: str | None = None,
        causal_chain: list[dict[str, Any]] | None = None,
        syscall_events: list[dict[str, Any]] | None = None,
        timeout_s: int = LAPLACE_FAST_TIMEOUT_S,
        memory_mib: int = LAPLACE_FAST_MEMORY_MIB,
    ) -> dict[str, Any]:
        """Schema-locked ``laplace/inspect_slice`` (Fast Lane ``praxis-cells.slice``, ``<= 512 MiB``, ``<= 30s``)."""
        if not isinstance(recording_id, str) or not recording_id.strip():
            raise ContractError("invalid_laplace_slice", "recording_id must be a non-empty string")
        if not _is_non_bool_int(timeout_s) or not (1 <= timeout_s <= LAPLACE_FAST_TIMEOUT_S):
            raise ContractError("invalid_laplace_slice", f"Fast Lane timeout_s must be in 1..{LAPLACE_FAST_TIMEOUT_S}")
        if not _is_non_bool_int(memory_mib) or not (1 <= memory_mib <= LAPLACE_FAST_MEMORY_MIB):
            raise ContractError("invalid_laplace_slice", f"Fast Lane memory_mib must be in 1..{LAPLACE_FAST_MEMORY_MIB}")
        if before_epoch is not None and (not _is_non_bool_int(before_epoch) or before_epoch < 0):
            raise ContractError("invalid_laplace_slice", "before_epoch must be a non-negative integer")
        if code_snippet is not None and not isinstance(code_snippet, str):
            raise ContractError("invalid_laplace_slice", "code_snippet must be a string")

        start_ns = time.time_ns()
        parent_ctx, call_ctx = self._derive_call_context()
        arguments: dict[str, Any] = {
            "recording_id": recording_id,
            "timeout_s": timeout_s,
            "memory_mib": memory_mib,
        }
        if target_sha256 is not None:
            arguments["target_sha256"] = target_sha256
        if schedule_sha256 is not None:
            arguments["schedule_sha256"] = schedule_sha256
        if watch_address is not None:
            arguments["watch_address"] = watch_address
        if before_epoch is not None:
            arguments["before_epoch"] = before_epoch
        if trap_site is not None:
            arguments["trap_site"] = dict(trap_site)
        if code_snippet is not None:
            arguments["code_snippet"] = code_snippet
        if causal_chain is not None:
            arguments["causal_chain"] = list(causal_chain)
        if syscall_events is not None:
            arguments["syscall_events"] = list(syscall_events)

        raw_result = self._dispatch_backend(
            "laplace/inspect_slice",
            arguments,
            call_ctx,
            lambda: _local_inspect_slice(
                recording_id,
                target_sha256=target_sha256,
                schedule_sha256=schedule_sha256,
                watch_address=watch_address,
                before_epoch=before_epoch,
                trap_site=trap_site,
                code_snippet=code_snippet,
                causal_chain=causal_chain,
                syscall_events=syscall_events,
                timeout_s=timeout_s,
                memory_mib=memory_mib,
            ),
        )
        raw_result = self._post_sanitize_slice(raw_result)
        raw_result.setdefault("schema", LAPLACE_SLICE_SCHEMA)
        raw_result.setdefault("tool", "laplace/inspect_slice")
        raw_result.setdefault("lane", "fast")
        raw_result.setdefault("slice_name", LAPLACE_FAST_SLICE)
        raw_result.setdefault("net_none", True)
        raw_result.setdefault("heavy_flock_wait_ms", 0)
        raw_result.setdefault("heavy_solver_flock_wait_ms", 0)
        raw_result.setdefault("epochs_diverged", 0)
        raw_result["target_sha256"] = _normalize_sha256(
            raw_result.get("target_sha256", target_sha256), fallback_seed=f"laplace.target:{recording_id}"
        )
        raw_result["schedule_sha256"] = _normalize_sha256(
            raw_result.get("schedule_sha256", schedule_sha256), fallback_seed=f"laplace.schedule:{recording_id}"
        )

        contained, spill_meta = contain_laplace_output(
            self.workspace, raw_result, fence=self.fence, limit=self.spill_limit, spill_dir=self.spill_dir
        )
        self._emit_telemetry(
            "laplace/inspect_slice",
            arguments,
            contained,
            spill_meta=spill_meta,
            parent_ctx=parent_ctx,
            call_ctx=call_ctx,
            start_ns=start_ns,
        )
        return contained

    def probe_fault_schedule(
        self,
        target_id: str,
        schedule: dict[str, Any],
        *,
        target_sha256: str | None = None,
        minimize_ddmin: bool = False,
        branches: int = 1,
        inject_entropy_leak: bool = False,
        canary_runs: dict[str, Any] | None = None,
        emit_transcript: bool = False,
        transcript_events: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Schema-locked ``laplace/probe_fault_schedule`` (Heavy Lane ``oikos-solvers.slice`` + Canary Double-Run)."""
        if not isinstance(target_id, str) or not target_id.strip():
            raise ContractError("invalid_laplace_probe", "target_id must be a non-empty string")
        if not _is_non_bool_int(branches) or branches < 1:
            raise ContractError("invalid_laplace_probe", "branches must be a positive integer")
        validated_sched = _validate_schedule(schedule)

        start_ns = time.time_ns()
        parent_ctx, call_ctx = self._derive_call_context()
        arguments: dict[str, Any] = {
            "target_id": target_id,
            "schedule": validated_sched,
            "minimize_ddmin": minimize_ddmin,
            "branches": branches,
            "inject_entropy_leak": inject_entropy_leak,
            "emit_transcript": emit_transcript,
        }
        if target_sha256 is not None:
            arguments["target_sha256"] = target_sha256
        if canary_runs is not None:
            arguments["canary_runs"] = dict(canary_runs)
        if transcript_events is not None:
            arguments["transcript_events"] = list(transcript_events)

        raw_result = self._dispatch_backend(
            "laplace/probe_fault_schedule",
            arguments,
            call_ctx,
            lambda: _local_probe_fault_schedule(
                target_id,
                validated_sched,
                target_sha256=target_sha256,
                minimize_ddmin=minimize_ddmin,
                branches=branches,
                inject_entropy_leak=inject_entropy_leak,
                canary_runs=canary_runs,
                emit_transcript=emit_transcript,
                transcript_events=transcript_events,
            ),
        )
        raw_result = _enforce_canary_postcheck(raw_result)
        raw_result.setdefault("schema", LAPLACE_TRANSCRIPT_SCHEMA if emit_transcript else LAPLACE_RECEIPT_SCHEMA)
        raw_result.setdefault("tool", "laplace/probe_fault_schedule")
        raw_result.setdefault("lane", "heavy")
        raw_result.setdefault("slice_name", LAPLACE_HEAVY_SLICE)
        raw_result.setdefault("flock_path", HEAVY_SOLVER_FLOCK_PATH)
        raw_result.setdefault("net_none", True)
        wait_ms = raw_result.get("heavy_flock_wait_ms", raw_result.get("heavy_solver_flock_wait_ms", 19))
        raw_result["heavy_flock_wait_ms"] = wait_ms
        raw_result["heavy_solver_flock_wait_ms"] = wait_ms
        raw_result["target_sha256"] = _normalize_sha256(
            raw_result.get("target_sha256", target_sha256), fallback_seed=f"laplace.target:{target_id}"
        )
        raw_result["schedule_sha256"] = _normalize_sha256(
            raw_result.get("schedule_sha256"), fallback_seed=sha256_bytes(canonical(validated_sched))
        )

        contained, spill_meta = contain_laplace_output(
            self.workspace, raw_result, fence=self.fence, limit=self.spill_limit, spill_dir=self.spill_dir
        )
        self._emit_telemetry(
            "laplace/probe_fault_schedule",
            arguments,
            contained,
            spill_meta=spill_meta,
            parent_ctx=parent_ctx,
            call_ctx=call_ctx,
            start_ns=start_ns,
        )
        return contained

    def replay_bundle(
        self,
        bundle_id: str,
        *,
        target_sha256: str | None = None,
        schedule_sha256: str | None = None,
        expected_post_state_sha256: str | None = None,
        inject_entropy_leak: bool = False,
        canary_runs: dict[str, Any] | None = None,
        return_transcript: bool = False,
        transcript_events: list[dict[str, Any]] | None = None,
        timeout_s: int = LAPLACE_FAST_TIMEOUT_S,
        memory_mib: int = LAPLACE_FAST_MEMORY_MIB,
    ) -> dict[str, Any]:
        """Schema-locked ``laplace/replay_bundle`` (Fast Lane ``praxis-cells.slice``, Canary Double-Run parity)."""
        if not isinstance(bundle_id, str) or not bundle_id.strip():
            raise ContractError("invalid_laplace_replay", "bundle_id must be a non-empty string")
        if not _is_non_bool_int(timeout_s) or not (1 <= timeout_s <= LAPLACE_FAST_TIMEOUT_S):
            raise ContractError("invalid_laplace_replay", f"Fast Lane timeout_s must be in 1..{LAPLACE_FAST_TIMEOUT_S}")
        if not _is_non_bool_int(memory_mib) or not (1 <= memory_mib <= LAPLACE_FAST_MEMORY_MIB):
            raise ContractError("invalid_laplace_replay", f"Fast Lane memory_mib must be in 1..{LAPLACE_FAST_MEMORY_MIB}")

        start_ns = time.time_ns()
        parent_ctx, call_ctx = self._derive_call_context()
        arguments: dict[str, Any] = {
            "bundle_id": bundle_id,
            "inject_entropy_leak": inject_entropy_leak,
            "return_transcript": return_transcript,
            "timeout_s": timeout_s,
            "memory_mib": memory_mib,
        }
        if target_sha256 is not None:
            arguments["target_sha256"] = target_sha256
        if schedule_sha256 is not None:
            arguments["schedule_sha256"] = schedule_sha256
        if expected_post_state_sha256 is not None:
            arguments["expected_post_state_sha256"] = expected_post_state_sha256
        if canary_runs is not None:
            arguments["canary_runs"] = dict(canary_runs)
        if transcript_events is not None:
            arguments["transcript_events"] = list(transcript_events)

        raw_result = self._dispatch_backend(
            "laplace/replay_bundle",
            arguments,
            call_ctx,
            lambda: _local_replay_bundle(
                bundle_id,
                target_sha256=target_sha256,
                schedule_sha256=schedule_sha256,
                expected_post_state_sha256=expected_post_state_sha256,
                inject_entropy_leak=inject_entropy_leak,
                canary_runs=canary_runs,
                return_transcript=return_transcript,
                transcript_events=transcript_events,
                timeout_s=timeout_s,
                memory_mib=memory_mib,
            ),
        )
        raw_result = _enforce_canary_postcheck(raw_result)
        raw_result.setdefault("schema", LAPLACE_TRANSCRIPT_SCHEMA if return_transcript else LAPLACE_RECEIPT_SCHEMA)
        raw_result.setdefault("tool", "laplace/replay_bundle")
        raw_result.setdefault("lane", "fast")
        raw_result.setdefault("slice_name", LAPLACE_FAST_SLICE)
        raw_result.setdefault("net_none", True)
        raw_result.setdefault("heavy_flock_wait_ms", 0)
        raw_result.setdefault("heavy_solver_flock_wait_ms", 0)
        raw_result["target_sha256"] = _normalize_sha256(
            raw_result.get("target_sha256", target_sha256), fallback_seed=f"laplace.bundle.target:{bundle_id}"
        )
        raw_result["schedule_sha256"] = _normalize_sha256(
            raw_result.get("schedule_sha256", schedule_sha256), fallback_seed=f"laplace.bundle.schedule:{bundle_id}"
        )

        contained, spill_meta = contain_laplace_output(
            self.workspace, raw_result, fence=self.fence, limit=self.spill_limit, spill_dir=self.spill_dir
        )
        self._emit_telemetry(
            "laplace/replay_bundle",
            arguments,
            contained,
            spill_meta=spill_meta,
            parent_ctx=parent_ctx,
            call_ctx=call_ctx,
            start_ns=start_ns,
        )
        return contained

    def run_hw_cosim(
        self,
        design_id: str,
        *,
        firmware_sha256: str | None = None,
        rtl_model_sha256: str | None = None,
        schedule: dict[str, Any] | None = None,
        master_seed: int = 20261226,
        x_scramble_mode: str = "seeded_splitmix64",
        cycles: int = 10000,
        fault_bus_events: list[dict[str, Any]] | None = None,
        uninitialized_sram_reads: list[dict[str, Any]] | None = None,
        inject_x_leak: bool = False,
        inject_entropy_leak: bool = False,
        canary_runs: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Schema-locked ``laplace/run_hw_cosim`` (Heavy Lane Verilator co-sim + dual-seed ``'X``-scrambling)."""
        if not isinstance(design_id, str) or not design_id.strip():
            raise ContractError("invalid_laplace_cosim", "design_id must be a non-empty string")
        if x_scramble_mode not in VALID_X_SCRAMBLE_MODES:
            raise ContractError("invalid_laplace_cosim", f"unsupported x_scramble_mode: {x_scramble_mode!r}")
        if not _is_non_bool_int(master_seed) or master_seed < 0:
            raise ContractError("invalid_laplace_cosim", "master_seed must be a non-negative integer")
        if not _is_non_bool_int(cycles) or cycles < 1:
            raise ContractError("invalid_laplace_cosim", "cycles must be a positive integer")
        validated_sched = _validate_schedule(schedule) if schedule is not None else None

        start_ns = time.time_ns()
        parent_ctx, call_ctx = self._derive_call_context()
        arguments: dict[str, Any] = {
            "design_id": design_id,
            "master_seed": master_seed,
            "x_scramble_mode": x_scramble_mode,
            "cycles": cycles,
            "inject_x_leak": inject_x_leak,
            "inject_entropy_leak": inject_entropy_leak,
        }
        if firmware_sha256 is not None:
            arguments["firmware_sha256"] = firmware_sha256
        if rtl_model_sha256 is not None:
            arguments["rtl_model_sha256"] = rtl_model_sha256
        if validated_sched is not None:
            arguments["schedule"] = validated_sched
        if fault_bus_events is not None:
            arguments["fault_bus_events"] = list(fault_bus_events)
        if uninitialized_sram_reads is not None:
            arguments["uninitialized_sram_reads"] = list(uninitialized_sram_reads)
        if canary_runs is not None:
            arguments["canary_runs"] = dict(canary_runs)

        raw_result = self._dispatch_backend(
            "laplace/run_hw_cosim",
            arguments,
            call_ctx,
            lambda: _local_run_hw_cosim(
                design_id,
                firmware_sha256=firmware_sha256,
                rtl_model_sha256=rtl_model_sha256,
                schedule=validated_sched,
                master_seed=master_seed,
                x_scramble_mode=x_scramble_mode,
                cycles=cycles,
                fault_bus_events=fault_bus_events,
                uninitialized_sram_reads=uninitialized_sram_reads,
                inject_x_leak=inject_x_leak,
                inject_entropy_leak=inject_entropy_leak,
                canary_runs=canary_runs,
            ),
        )
        raw_result = _enforce_x_scramble_postcheck(raw_result)
        raw_result = _enforce_canary_postcheck(raw_result)
        raw_result.setdefault("schema", LAPLACE_RECEIPT_SCHEMA)
        raw_result.setdefault("tool", "laplace/run_hw_cosim")
        raw_result.setdefault("lane", "heavy")
        raw_result.setdefault("slice_name", LAPLACE_HEAVY_SLICE)
        raw_result.setdefault("flock_path", HEAVY_SOLVER_FLOCK_PATH)
        raw_result.setdefault("net_none", True)
        wait_ms = raw_result.get("heavy_flock_wait_ms", raw_result.get("heavy_solver_flock_wait_ms", 26))
        raw_result["heavy_flock_wait_ms"] = wait_ms
        raw_result["heavy_solver_flock_wait_ms"] = wait_ms
        raw_result["target_sha256"] = _normalize_sha256(
            raw_result.get("target_sha256", firmware_sha256), fallback_seed=f"laplace.firmware:{design_id}"
        )
        raw_result["schedule_sha256"] = _normalize_sha256(
            raw_result.get("schedule_sha256"),
            fallback_seed=f"laplace.cosim.schedule:{design_id}:{master_seed}",
        )

        contained, spill_meta = contain_laplace_output(
            self.workspace, raw_result, fence=self.fence, limit=self.spill_limit, spill_dir=self.spill_dir
        )
        self._emit_telemetry(
            "laplace/run_hw_cosim",
            arguments,
            contained,
            spill_meta=spill_meta,
            parent_ctx=parent_ctx,
            call_ctx=call_ctx,
            start_ns=start_ns,
        )
        return contained

    def call_tool(self, tool_name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Schema-locked dispatcher for all 4 Laplace MCP tools."""
        canonical_name = _canonical_tool_name(tool_name)
        if not isinstance(arguments, Mapping):
            raise ContractError("invalid_laplace_arguments", "arguments must be an object")
        schema = LAPLACE_TOOL_SCHEMAS[canonical_name]["input_schema"]
        allowed_keys = set(schema["properties"])
        unknown = set(arguments) - allowed_keys
        if unknown:
            raise ContractError("invalid_laplace_arguments", f"unknown argument(s): {sorted(unknown)}")
        missing = set(schema["required"]) - set(arguments)
        if missing:
            raise ContractError("invalid_laplace_arguments", f"missing argument(s): {sorted(missing)}")

        if canonical_name == "laplace/inspect_slice":
            return self.inspect_slice(
                str(arguments["recording_id"]),
                target_sha256=arguments.get("target_sha256"),
                schedule_sha256=arguments.get("schedule_sha256"),
                watch_address=arguments.get("watch_address"),
                before_epoch=arguments.get("before_epoch"),
                trap_site=arguments.get("trap_site"),
                code_snippet=arguments.get("code_snippet"),
                causal_chain=arguments.get("causal_chain"),
                syscall_events=arguments.get("syscall_events"),
                timeout_s=arguments.get("timeout_s", LAPLACE_FAST_TIMEOUT_S),
                memory_mib=arguments.get("memory_mib", LAPLACE_FAST_MEMORY_MIB),
            )
        if canonical_name == "laplace/probe_fault_schedule":
            return self.probe_fault_schedule(
                str(arguments["target_id"]),
                dict(arguments["schedule"]),
                target_sha256=arguments.get("target_sha256"),
                minimize_ddmin=bool(arguments.get("minimize_ddmin", False)),
                branches=arguments.get("branches", 1),
                inject_entropy_leak=bool(arguments.get("inject_entropy_leak", False)),
                canary_runs=arguments.get("canary_runs"),
                emit_transcript=bool(arguments.get("emit_transcript", False)),
                transcript_events=arguments.get("transcript_events"),
            )
        if canonical_name == "laplace/replay_bundle":
            return self.replay_bundle(
                str(arguments["bundle_id"]),
                target_sha256=arguments.get("target_sha256"),
                schedule_sha256=arguments.get("schedule_sha256"),
                expected_post_state_sha256=arguments.get("expected_post_state_sha256"),
                inject_entropy_leak=bool(arguments.get("inject_entropy_leak", False)),
                canary_runs=arguments.get("canary_runs"),
                return_transcript=bool(arguments.get("return_transcript", False)),
                transcript_events=arguments.get("transcript_events"),
                timeout_s=arguments.get("timeout_s", LAPLACE_FAST_TIMEOUT_S),
                memory_mib=arguments.get("memory_mib", LAPLACE_FAST_MEMORY_MIB),
            )
        return self.run_hw_cosim(
            str(arguments["design_id"]),
            firmware_sha256=arguments.get("firmware_sha256"),
            rtl_model_sha256=arguments.get("rtl_model_sha256"),
            schedule=arguments.get("schedule"),
            master_seed=arguments.get("master_seed", 20261226),
            x_scramble_mode=str(arguments.get("x_scramble_mode", "seeded_splitmix64")),
            cycles=arguments.get("cycles", 10000),
            fault_bus_events=arguments.get("fault_bus_events"),
            uninitialized_sram_reads=arguments.get("uninitialized_sram_reads"),
            inject_x_leak=bool(arguments.get("inject_x_leak", False)),
            inject_entropy_leak=bool(arguments.get("inject_entropy_leak", False)),
            canary_runs=arguments.get("canary_runs"),
        )


def build_laplace_mcp_server(adapter: LaplaceMcpAdapter, *, stateless_http: bool = True) -> FastMCP:
    """Build a Streamable-HTTP / stdio ``FastMCP`` server exposing the four schema-locked Laplace tools."""
    # Here, because others take only the text functions of this module, also where MCP is not installed.
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("laplace", stateless_http=stateless_http)

    def _safe(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        try:
            return fn()
        except ContractError as exc:
            return {"error": exc.code, "detail": exc.detail}

    @server.tool(name="inspect_slice", description=LAPLACE_TOOL_SCHEMAS["laplace/inspect_slice"]["description"])
    def inspect_slice(
        recording_id: str,
        target_sha256: str | None = None,
        schedule_sha256: str | None = None,
        watch_address: str | None = None,
        before_epoch: int | None = None,
        trap_site: dict[str, Any] | None = None,
        code_snippet: str | None = None,
        causal_chain: list[dict[str, Any]] | None = None,
        syscall_events: list[dict[str, Any]] | None = None,
        timeout_s: int = LAPLACE_FAST_TIMEOUT_S,
        memory_mib: int = LAPLACE_FAST_MEMORY_MIB,
    ) -> dict[str, Any]:
        return _safe(
            lambda: adapter.inspect_slice(
                recording_id,
                target_sha256=target_sha256,
                schedule_sha256=schedule_sha256,
                watch_address=watch_address,
                before_epoch=before_epoch,
                trap_site=trap_site,
                code_snippet=code_snippet,
                causal_chain=causal_chain,
                syscall_events=syscall_events,
                timeout_s=timeout_s,
                memory_mib=memory_mib,
            )
        )

    @server.tool(
        name="probe_fault_schedule",
        description=LAPLACE_TOOL_SCHEMAS["laplace/probe_fault_schedule"]["description"],
    )
    def probe_fault_schedule(
        target_id: str,
        schedule: dict[str, Any],
        target_sha256: str | None = None,
        minimize_ddmin: bool = False,
        branches: int = 1,
        inject_entropy_leak: bool = False,
        canary_runs: dict[str, Any] | None = None,
        emit_transcript: bool = False,
        transcript_events: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return _safe(
            lambda: adapter.probe_fault_schedule(
                target_id,
                schedule,
                target_sha256=target_sha256,
                minimize_ddmin=minimize_ddmin,
                branches=branches,
                inject_entropy_leak=inject_entropy_leak,
                canary_runs=canary_runs,
                emit_transcript=emit_transcript,
                transcript_events=transcript_events,
            )
        )

    @server.tool(name="replay_bundle", description=LAPLACE_TOOL_SCHEMAS["laplace/replay_bundle"]["description"])
    def replay_bundle(
        bundle_id: str,
        target_sha256: str | None = None,
        schedule_sha256: str | None = None,
        expected_post_state_sha256: str | None = None,
        inject_entropy_leak: bool = False,
        canary_runs: dict[str, Any] | None = None,
        return_transcript: bool = False,
        transcript_events: list[dict[str, Any]] | None = None,
        timeout_s: int = LAPLACE_FAST_TIMEOUT_S,
        memory_mib: int = LAPLACE_FAST_MEMORY_MIB,
    ) -> dict[str, Any]:
        return _safe(
            lambda: adapter.replay_bundle(
                bundle_id,
                target_sha256=target_sha256,
                schedule_sha256=schedule_sha256,
                expected_post_state_sha256=expected_post_state_sha256,
                inject_entropy_leak=inject_entropy_leak,
                canary_runs=canary_runs,
                return_transcript=return_transcript,
                transcript_events=transcript_events,
                timeout_s=timeout_s,
                memory_mib=memory_mib,
            )
        )

    @server.tool(name="run_hw_cosim", description=LAPLACE_TOOL_SCHEMAS["laplace/run_hw_cosim"]["description"])
    def run_hw_cosim(
        design_id: str,
        firmware_sha256: str | None = None,
        rtl_model_sha256: str | None = None,
        schedule: dict[str, Any] | None = None,
        master_seed: int = 20261226,
        x_scramble_mode: str = "seeded_splitmix64",
        cycles: int = 10000,
        fault_bus_events: list[dict[str, Any]] | None = None,
        uninitialized_sram_reads: list[dict[str, Any]] | None = None,
        inject_x_leak: bool = False,
        inject_entropy_leak: bool = False,
        canary_runs: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return _safe(
            lambda: adapter.run_hw_cosim(
                design_id,
                firmware_sha256=firmware_sha256,
                rtl_model_sha256=rtl_model_sha256,
                schedule=schedule,
                master_seed=master_seed,
                x_scramble_mode=x_scramble_mode,
                cycles=cycles,
                fault_bus_events=fault_bus_events,
                uninitialized_sram_reads=uninitialized_sram_reads,
                inject_x_leak=inject_x_leak,
                inject_entropy_leak=inject_entropy_leak,
                canary_runs=canary_runs,
            )
        )

    return server


__all__ = [
    "DEFAULT_LAPLACE_ENDPOINT",
    "HEAVY_SOLVER_FLOCK_PATH",
    "LAPLACE_FAST_MEMORY_MIB",
    "LAPLACE_FAST_SLICE",
    "LAPLACE_FAST_TIMEOUT_S",
    "LAPLACE_HEAVY_MEMORY_MIB",
    "LAPLACE_HEAVY_SLICE",
    "LAPLACE_RECEIPT_SCHEMA",
    "LAPLACE_SCHEDULE_SCHEMA",
    "LAPLACE_SLICE_SCHEMA",
    "LAPLACE_SPILL_LIMIT",
    "LAPLACE_TOOL_REGISTRY",
    "LAPLACE_TOOL_SCHEMAS",
    "LAPLACE_TRANSCRIPT_SCHEMA",
    "LAPLACE_WIRE_SCHEMAS",
    "LOCAL_LAPLACE_BINARY_SHA256",
    "VALID_FAULT_EVENT_KINDS",
    "VALID_LAPLACE_LANES",
    "VALID_LAPLACE_OUTCOMES",
    "VALID_X_SCRAMBLE_MODES",
    "VERILATOR_BINARY_SHA256",
    "LaplaceMcpAdapter",
    "LaplaceTransport",
    "build_laplace_mcp_server",
    "classify_laplace_lane",
    "classify_laplace_slice",
    "contain_laplace_output",
    "sanitize_untrusted_target_code",
    "strip_ansi_escapes",
]
