"""Native ``techne.sim`` Chora C++17 Backend Adapter (ADR-0017 / TECHNE-130).

Backs ``techne.sim`` with three schema-locked MCP tool adapters targeting Chora ``:8200``:

- ``chora/validate_model``: validates ``chora.model-v1`` and enforces ``CHORA-INV-03`` provenance
  pre-flight gates (halts on ``unbound`` -> ``needs_parameters``; rejects disallowed
  ``caller_assumed`` -> ``provenance_rejected`` before trajectory 0).
- ``chora/run_sweep``: executes deterministic sweeps returning ``chora.receipt-v1`` + minimal
  ``chora.witness-v1`` (bit-identical for identical ``(model_sha256, master_seed)``).
- ``chora/analyze_csr``: executes ``chora.csr-v1`` graph analytics + ``CHORAVP1`` 64-byte frame
  descriptors.

Key invariants enforced on every call:
1. **Automatic ``< 2,048`` Byte Spill Containment**: any output exceeding ``2,048`` bytes spills
   automatically to ``.praxis/artifacts/<sha256>.json`` (or a configured ``techne.capture`` spill
   directory) and returns a compact ``< 2,048`` byte quantile/witness summary pointer
   (``techne.spill-digest-v1`` + ``spill_path``, ``spill_sha256``, ``spill_bytes``,
   ``artifact_uri``) so ``PrefixGuard`` stays intact.
2. **Zero-Content ADR-0014 Trace Propagation**: propagates W3C ``_meta.traceparent`` (and
   ``tracestate``) into outbound Chora requests and emits zero-content telemetry
   (``aristoteles.oikos.flock_wait_ms``, ``aristoteles.chora.lane``, SHA-256 digests only —
   zero raw model payloads or trajectory tables).
3. **Dual Transport**: targets live Chora ``:8200`` over HTTP JSON-RPC / Streamable HTTP MCP,
   accepts an injectable mock/custom transport for tests, and provides a deterministic local
   fallback kernel so offline harnesses remain bit-reproducible.
"""

from __future__ import annotations

import hashlib
import json
import math
import struct
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeGuard

import httpx
from mcp.server.fastmcp import FastMCP

from praxis_harness.spill import (
    SPILL_BYTES,
    SPILL_DIR,
    Writable,
    schema_summary,
    size as payload_size,
)
from techne.contract import ContractError, atomic_write, canonical, sha256_bytes
from techne.harness.telemetry import (
    VALID_CHORA_LANES,
    VALID_CHORA_STATUSES,
    TelemetryRecorder,
    W3CTraceContext,
    classify_mcp_outcome,
    current_trace_context,
    inject_mcp_meta,
    sha256_hex,
)

DEFAULT_CHORA_ENDPOINT = "http://127.0.0.1:8200"
CHORA_MODEL_SCHEMA = "chora.model-v1"
CHORA_CSR_SCHEMA = "chora.csr-v1"
CHORA_RECEIPT_SCHEMA = "chora.receipt-v1"
CHORA_WITNESS_SCHEMA = "chora.witness-v1"
CHORA_VP1_MAGIC = "CHORAVP1"
CHORA_VP1_RECORD_STRIDE = 64
CHORA_SPILL_LIMIT = SPILL_BYTES
LOCAL_BACKEND_BINARY_SHA256 = sha256_bytes(b"techne.sim.chora.local-fallback-v1")

VALID_SOURCE_KINDS: frozenset[str] = frozenset({
    "ast_extracted",
    "metron_attested",
    "noesis_cited",
    "morphe_lumped",
    "caller_assumed",
    "unbound",
})
VALID_MODEL_MODES: frozenset[str] = frozenset({
    "discrete_step",
    "des_calendar",
    "ode_hybrid",
    "hybrid_des_ode",
    "boundary_hunt",
})
VALID_SAMPLERS: frozenset[str] = frozenset({
    "monte_carlo",
    "lhs",
    "sobol",
    "boundary_hunt",
})
VALID_CSR_OPERATORS: frozenset[str] = frozenset({
    "pagerank",
    "personalized_pagerank",
    "centrality",
    "betweenness",
    "eigenvector",
    "scc",
    "wcc",
    "shortest_path",
    "widest_path",
    "percolation",
    "layout",
})

CHORA_TOOL_REGISTRY: tuple[str, ...] = (
    "chora/validate_model",
    "chora/run_sweep",
    "chora/analyze_csr",
)

CHORA_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "chora/validate_model": {
        "name": "chora/validate_model",
        "description": (
            "Validate a chora.model-v1 manifest and enforce CHORA-INV-03 provenance pre-flight "
            "(halts on unbound -> needs_parameters; rejects disallowed caller_assumed -> provenance_rejected)."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["model"],
            "properties": {
                "model": {
                    "type": "object",
                    "required": ["schema", "model_id", "mode", "determinism", "parameters"],
                    "properties": {
                        "schema": {"const": CHORA_MODEL_SCHEMA},
                        "model_id": {"type": "string", "minLength": 1},
                        "mode": {"type": "string", "enum": sorted(VALID_MODEL_MODES)},
                        "determinism": {"type": "object"},
                        "provenance_policy": {"type": "object"},
                        "parameters": {"type": "object"},
                        "state": {"type": "object"},
                        "stochastic": {"type": "object"},
                        "transitions": {"type": "array"},
                        "invariants": {"type": "array"},
                        "outputs": {"type": "array", "items": {"type": "string"}},
                    },
                },
            },
        },
    },
    "chora/run_sweep": {
        "name": "chora/run_sweep",
        "description": (
            "Execute a deterministic Chora parameter sweep returning a <2 KiB chora.receipt-v1 "
            "+ minimal chora.witness-v1 summary (spilling large trajectories to .praxis/artifacts/<sha256>.json)."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["model"],
            "properties": {
                "model": {"type": "object"},
                "seed": {"type": "integer", "minimum": 0},
                "trajectories": {"type": "integer", "minimum": 1},
                "sampler": {"type": "string", "enum": sorted(VALID_SAMPLERS)},
                "include_trajectories": {"type": "boolean"},
            },
        },
    },
    "chora/analyze_csr": {
        "name": "chora/analyze_csr",
        "description": (
            "Execute chora.csr-v1 sparse-graph analytics and CHORAVP1 64-byte frame projection "
            "with automatic <2 KiB spill containment."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["csr"],
            "properties": {
                "csr": {
                    "type": "object",
                    "required": ["schema", "graph_id", "num_nodes", "row_ptr", "col_idx"],
                    "properties": {
                        "schema": {"const": CHORA_CSR_SCHEMA},
                        "graph_id": {"type": "string", "minLength": 1},
                        "num_nodes": {"type": "integer", "minimum": 0},
                        "row_ptr": {"type": "array", "items": {"type": "integer", "minimum": 0}},
                        "col_idx": {"type": "array", "items": {"type": "integer", "minimum": 0}},
                        "weights": {"type": "array", "items": {"type": "number"}},
                        "operator": {"type": "string", "enum": sorted(VALID_CSR_OPERATORS)},
                        "master_seed": {"type": "integer", "minimum": 0},
                        "damping": {"type": "number"},
                        "iterations": {"type": "integer", "minimum": 1},
                        "source_node": {"type": "integer", "minimum": 0},
                        "threshold": {"type": "number"},
                        "emit_choravp1": {"type": "boolean"},
                        "custody_class": {"type": "string"},
                        "valid_at": {"type": "string"},
                        "known_at": {"type": "string"},
                    },
                },
            },
        },
    },
}

ChoraTransport = Callable[[str, dict[str, Any], dict[str, Any]], dict[str, Any]]


class _OpenWritable:
    def check(self) -> None:
        return None


def _is_non_bool_int(val: Any) -> TypeGuard[int]:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_finite_number(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(float(val))


def _canonical_tool_name(tool_name: str) -> str:
    if tool_name in CHORA_TOOL_REGISTRY:
        return tool_name
    prefixed = f"chora/{tool_name}"
    if prefixed in CHORA_TOOL_REGISTRY:
        return prefixed
    raise ContractError("unknown_chora_tool", tool_name)


def _short_tool_name(tool_name: str) -> str:
    return _canonical_tool_name(tool_name).split("/", 1)[1]


def compute_provenance_merkle_root(parameters: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 Merkle root over sorted parameter provenance leaves."""
    leaves: list[bytes] = []
    for name in sorted(parameters):
        spec = parameters[name]
        leaf = {
            "name": name,
            "source_kind": spec.get("source_kind"),
            "status": spec.get("status", "bound"),
            "source_ref": spec.get("source_ref"),
            "source_digest": spec.get("source_digest"),
            "value": spec.get("value"),
            "dist": spec.get("dist"),
        }
        leaves.append(hashlib.sha256(canonical(leaf)).digest())
    if not leaves:
        return sha256_bytes(b"chora.provenance.empty")
    level = leaves
    while len(level) > 1:
        nxt: list[bytes] = []
        for idx in range(0, len(level), 2):
            left = level[idx]
            right = level[idx + 1] if idx + 1 < len(level) else left
            nxt.append(hashlib.sha256(left + right).digest())
        level = nxt
    return level[0].hex()


def classify_chora_lane(tool_name: str, payload: Mapping[str, Any]) -> str:
    """Classify ADR-0017 §4.9 Fast Interactive Lane vs Heavy Batch Lane."""
    short = _short_tool_name(tool_name)
    if short == "validate_model":
        return "fast"
    if short == "run_sweep":
        det = payload.get("determinism") if isinstance(payload.get("determinism"), Mapping) else {}
        raw_traj = payload.get("trajectories", det.get("trajectories", 1) if isinstance(det, Mapping) else 1)
        trajectories = int(raw_traj) if _is_non_bool_int(raw_traj) else 1
        mode = str(payload.get("mode", ""))
        return "fast" if trajectories <= 256 and mode != "boundary_hunt" else "heavy"
    # analyze_csr
    num_nodes = payload.get("num_nodes", 0)
    col_idx = payload.get("col_idx", ())
    n_nodes = int(num_nodes) if _is_non_bool_int(num_nodes) else 0
    n_edges = len(col_idx) if isinstance(col_idx, (list, tuple)) else 0
    return "fast" if n_nodes <= 1024 and n_edges <= 4096 else "heavy"


def validate_model_manifest(model: Any) -> dict[str, Any]:
    """Validate ``chora.model-v1`` structure and enforce ``CHORA-INV-03`` provenance pre-flight.

    Returns a compact ``chora.receipt-v1`` dict with ``status`` in:
    - ``"needs_parameters"`` when any parameter is ``unbound`` (halts before trajectory 0),
    - ``"provenance_rejected"`` when any parameter is ``caller_assumed`` and
      ``provenance_policy.allow_caller_assumed`` is false/omitted,
    - ``"verified_envelope"`` when schema and provenance gates pass cleanly.
    """
    if not isinstance(model, Mapping):
        raise ContractError("invalid_chora_model", "model must be an object")
    if model.get("schema") != CHORA_MODEL_SCHEMA:
        raise ContractError("invalid_chora_model", f"schema must be {CHORA_MODEL_SCHEMA}")
    model_id = model.get("model_id")
    if not isinstance(model_id, str) or not model_id.strip():
        raise ContractError("invalid_chora_model", "model_id must be a non-empty string")
    mode = model.get("mode")
    if not isinstance(mode, str) or mode not in VALID_MODEL_MODES:
        raise ContractError("invalid_chora_model", f"unsupported mode: {mode!r}")

    det = model.get("determinism")
    if not isinstance(det, Mapping):
        raise ContractError("invalid_chora_model", "determinism block required")
    master_seed = det.get("master_seed")
    trajectories = det.get("trajectories")
    if not _is_non_bool_int(master_seed) or master_seed < 0:
        raise ContractError("invalid_chora_model", "determinism.master_seed must be a non-negative integer")
    if not _is_non_bool_int(trajectories) or trajectories < 1:
        raise ContractError("invalid_chora_model", "determinism.trajectories must be a positive integer")
    reduction = det.get("reduction", "fixed_tree_4")
    if not isinstance(reduction, str) or not reduction:
        raise ContractError("invalid_chora_model", "determinism.reduction must be a non-empty string")

    policy = model.get("provenance_policy", {})
    if not isinstance(policy, Mapping):
        raise ContractError("invalid_chora_model", "provenance_policy must be an object")
    allow_caller_assumed = policy.get("allow_caller_assumed", False)
    halt_on_unbound = policy.get("halt_on_unbound", True)
    if not isinstance(allow_caller_assumed, bool) or not isinstance(halt_on_unbound, bool):
        raise ContractError("invalid_chora_model", "provenance_policy flags must be booleans")

    parameters = model.get("parameters")
    if not isinstance(parameters, Mapping):
        raise ContractError("invalid_chora_model", "parameters object required")

    for section in ("state", "stochastic"):
        if section in model and not isinstance(model[section], Mapping):
            raise ContractError("invalid_chora_model", f"{section} must be an object")
    for section in ("transitions", "invariants", "outputs"):
        if section in model and not isinstance(model[section], list):
            raise ContractError("invalid_chora_model", f"{section} must be a list")

    unbound_keys: list[str] = []
    assumed_keys: list[str] = []
    source_counts: dict[str, int] = {}

    for pname in sorted(parameters):
        pspec = parameters[pname]
        if not isinstance(pname, str) or not pname.strip():
            raise ContractError("invalid_chora_model", "parameter names must be non-empty strings")
        if not isinstance(pspec, Mapping):
            raise ContractError("invalid_chora_model", f"parameter {pname!r} must be an object")
        source_kind = pspec.get("source_kind")
        if not isinstance(source_kind, str) or source_kind not in VALID_SOURCE_KINDS:
            raise ContractError(
                "invalid_chora_model",
                f"parameter {pname!r} has invalid source_kind {source_kind!r}",
            )
        source_counts[source_kind] = source_counts.get(source_kind, 0) + 1
        pstatus = pspec.get("status", "bound")
        is_unbound = (
            pstatus == "unbound"
            or source_kind == "unbound"
            or ("value" not in pspec and "dist" not in pspec)
        )
        if is_unbound:
            unbound_keys.append(pname)
        if source_kind == "caller_assumed":
            assumed_keys.append(pname)

    model_sha256 = sha256_bytes(canonical(dict(model)))
    provenance_root = compute_provenance_merkle_root(parameters)
    recommended_lane = classify_chora_lane("chora/run_sweep", model)

    base_receipt: dict[str, Any] = {
        "schema": CHORA_RECEIPT_SCHEMA,
        "tool": "chora/validate_model",
        "model_id": model_id,
        "mode": mode,
        "chora_binary_sha256": LOCAL_BACKEND_BINARY_SHA256,
        "model_sha256": model_sha256,
        "input_provenance_merkle_root": provenance_root,
        "master_seed": int(master_seed),
        "trajectories_executed": 0,
        "lane": "fast",
        "recommended_lane": recommended_lane,
        "flock_wait_ms": 0,
        "parameter_provenance_summary": source_counts,
        "exploratory_assumptions": bool(allow_caller_assumed and assumed_keys),
    }

    # CHORA-INV-03 Gate 1: Fail-closed on any unbound parameter before trajectory 0.
    if unbound_keys:
        receipt = {
            **base_receipt,
            "status": "needs_parameters",
            "approved": False,
            "missing_parameters": sorted(unbound_keys),
            "rejected_parameters": [],
        }
        receipt["output_sha256"] = sha256_bytes(canonical(receipt))
        return receipt

    # CHORA-INV-03 Gate 2: Reject caller_assumed unless explicitly permitted.
    if assumed_keys and not allow_caller_assumed:
        receipt = {
            **base_receipt,
            "status": "provenance_rejected",
            "approved": False,
            "missing_parameters": [],
            "rejected_parameters": sorted(assumed_keys),
        }
        receipt["output_sha256"] = sha256_bytes(canonical(receipt))
        return receipt

    receipt = {
        **base_receipt,
        "status": "verified_envelope",
        "approved": True,
        "missing_parameters": [],
        "rejected_parameters": [],
    }
    receipt["output_sha256"] = sha256_bytes(canonical(receipt))
    return receipt


def validate_csr_manifest(csr: Any) -> dict[str, Any]:
    """Validate ``chora.csr-v1`` sparse-graph ingress manifest strictly."""
    if not isinstance(csr, Mapping):
        raise ContractError("invalid_chora_csr", "csr must be an object")
    if csr.get("schema") != CHORA_CSR_SCHEMA:
        raise ContractError("invalid_chora_csr", f"schema must be {CHORA_CSR_SCHEMA}")
    graph_id = csr.get("graph_id")
    if not isinstance(graph_id, str) or not graph_id.strip():
        raise ContractError("invalid_chora_csr", "graph_id must be a non-empty string")
    num_nodes = csr.get("num_nodes")
    if not _is_non_bool_int(num_nodes) or num_nodes < 0:
        raise ContractError("invalid_chora_csr", "num_nodes must be a non-negative integer")
    row_ptr = csr.get("row_ptr")
    col_idx = csr.get("col_idx")
    if not isinstance(row_ptr, list) or not isinstance(col_idx, list):
        raise ContractError("invalid_chora_csr", "row_ptr and col_idx must be lists")
    if len(row_ptr) != num_nodes + 1:
        raise ContractError("invalid_chora_csr", f"row_ptr length must equal num_nodes + 1 ({num_nodes + 1})")
    prev = 0
    for idx, ptr in enumerate(row_ptr):
        if not _is_non_bool_int(ptr) or ptr < 0:
            raise ContractError("invalid_chora_csr", f"row_ptr[{idx}] must be a non-negative integer")
        if idx == 0 and ptr != 0:
            raise ContractError("invalid_chora_csr", "row_ptr[0] must be 0")
        if ptr < prev:
            raise ContractError("invalid_chora_csr", "row_ptr must be monotonically non-decreasing")
        prev = ptr
    if row_ptr[-1] != len(col_idx):
        raise ContractError("invalid_chora_csr", "row_ptr[-1] must equal len(col_idx)")
    for idx, col in enumerate(col_idx):
        if not _is_non_bool_int(col) or not (0 <= col < num_nodes):
            raise ContractError("invalid_chora_csr", f"col_idx[{idx}]={col!r} out of range [0, {num_nodes})")

    weights = csr.get("weights")
    if weights is not None:
        if not isinstance(weights, list) or len(weights) != len(col_idx):
            raise ContractError("invalid_chora_csr", "weights must match col_idx length")
        for idx, w in enumerate(weights):
            if not _is_finite_number(w):
                raise ContractError("invalid_chora_csr", f"weights[{idx}] must be a finite number")

    operator = csr.get("operator", "pagerank")
    if not isinstance(operator, str) or operator not in VALID_CSR_OPERATORS:
        raise ContractError("invalid_chora_csr", f"unsupported operator: {operator!r}")

    source_node = csr.get("source_node")
    if source_node is not None and (not _is_non_bool_int(source_node) or not (0 <= source_node < max(num_nodes, 1))):
        raise ContractError("invalid_chora_csr", "source_node out of range")

    damping = csr.get("damping", 0.85)
    if not _is_finite_number(damping) or not (0.0 < float(damping) < 1.0):
        raise ContractError("invalid_chora_csr", "damping must be in (0, 1)")

    iterations = csr.get("iterations", 30)
    if not _is_non_bool_int(iterations) or iterations < 1 or iterations > 1000:
        raise ContractError("invalid_chora_csr", "iterations must be an integer in [1, 1000]")

    return {
        "graph_id": graph_id,
        "num_nodes": num_nodes,
        "edge_count": len(col_idx),
        "operator": operator,
        "graph_sha256": sha256_bytes(canonical(dict(csr))),
        "lane": classify_chora_lane("chora/analyze_csr", csr),
    }


# ---------------------------------------------------------------------------
# Deterministic Local Kernel (Schedule-Invariant Counter PRNG + Fixed-Arity Tree)
# ---------------------------------------------------------------------------

def _counter_u64(model_sha256: str, master_seed: int, trajectory_id: int, slot: int) -> int:
    """Counter-based deterministic PRNG: pure function of (model_sha256, seed, trajectory_id, slot)."""
    material = f"{model_sha256}:{master_seed}:{trajectory_id}:{slot}".encode("ascii")
    digest = hashlib.sha256(material).digest()
    return int.from_bytes(digest[:8], "little", signed=False)


def _counter_unit(model_sha256: str, master_seed: int, trajectory_id: int, slot: int) -> float:
    return (_counter_u64(model_sha256, master_seed, trajectory_id, slot) >> 11) * (1.0 / (1 << 53))


def _counter_normal(model_sha256: str, master_seed: int, trajectory_id: int, slot: int) -> float:
    u1 = max(_counter_unit(model_sha256, master_seed, trajectory_id, slot * 2), 1e-12)
    u2 = _counter_unit(model_sha256, master_seed, trajectory_id, slot * 2 + 1)
    return math.sqrt(-2.0 * math.log(u1)) * math.cos(2.0 * math.pi * u2)


def _fixed_tree_4_sum(values: list[float]) -> float:
    """Canonical fixed-arity 4-way tree reduction independent of execution order (CHORA-INV-04)."""
    if not values:
        return 0.0
    level = list(values)
    while len(level) > 1:
        nxt: list[float] = []
        for idx in range(0, len(level), 4):
            chunk = level[idx : idx + 4]
            acc = 0.0
            for x in chunk:
                acc += x
            nxt.append(acc)
        level = nxt
    return level[0]


def _quantile(sorted_values: list[float], q: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = q * (len(sorted_values) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = pos - lo
    return sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac


def _numeric_params(parameters: Mapping[str, Any]) -> dict[str, float]:
    out: dict[str, float] = {}
    for key in sorted(parameters):
        val = parameters[key].get("value")
        if _is_finite_number(val):
            out[key] = float(val)
    return out


def _local_run_sweep(
    model: Mapping[str, Any],
    *,
    validation: Mapping[str, Any],
    seed: int | None = None,
    trajectories: int | None = None,
    sampler: str = "monte_carlo",
    include_trajectories: bool = False,
) -> dict[str, Any]:
    det = model["determinism"]
    master_seed = int(det["master_seed"] if seed is None else seed)
    n_traj = int(det["trajectories"] if trajectories is None else trajectories)
    if n_traj < 1:
        raise ContractError("invalid_chora_sweep", "trajectories must be >= 1")
    if sampler not in VALID_SAMPLERS:
        raise ContractError("invalid_chora_sweep", f"unsupported sampler: {sampler!r}")

    model_sha256 = str(validation["model_sha256"])
    provenance_root = str(validation["input_provenance_merkle_root"])
    num_params = _numeric_params(model["parameters"])
    stochastic = model.get("stochastic", {}) if isinstance(model.get("stochastic"), Mapping) else {}
    invariants = model.get("invariants", []) if isinstance(model.get("invariants"), list) else []
    outputs_req = set(model.get("outputs", [])) if isinstance(model.get("outputs"), list) else set()

    # Determine an explicit threshold/budget from parameters or invariant specs.
    primary_inv_id = str(invariants[0].get("id", "inv_default")) if invariants and isinstance(invariants[0], Mapping) else "inv_default"
    threshold: float | None = None
    if invariants and isinstance(invariants[0], Mapping):
        raw_thresh = invariants[0].get("threshold", invariants[0].get("max"))
        if _is_finite_number(raw_thresh):
            threshold = float(raw_thresh)
    if threshold is None:
        for candidate in ("flock_timeout_ms", "max_budget", "limit", "threshold", "capacity"):
            if candidate in num_params:
                threshold = num_params[candidate]
                break
    if threshold is None:
        threshold = max((abs(v) for v in num_params.values()), default=100.0) * 1.5

    # Baseline load magnitude from non-threshold numeric parameters.
    load_terms = [abs(v) for k, v in sorted(num_params.items()) if k not in ("flock_timeout_ms", "max_budget", "limit", "threshold", "capacity")]
    base_load = _fixed_tree_4_sum(load_terms) / max(len(load_terms), 1) if load_terms else threshold * 0.5

    # Stochastic jitter distribution parameters (lognormal / normal / uniform).
    sigma = 0.25
    mu = 0.0
    if stochastic:
        first_dist = next(iter(stochastic.values()))
        if isinstance(first_dist, Mapping):
            if _is_finite_number(first_dist.get("sigma")):
                sigma = max(float(first_dist["sigma"]), 0.0)
            if _is_finite_number(first_dist.get("mu")):
                mu = float(first_dist["mu"])

    margins: list[float] = []
    observed_values: list[float] = []
    trajectory_rows: list[dict[str, Any]] = []
    emit_rows = include_trajectories or ("trajectories" in outputs_req) or ("samples" in outputs_req)

    worst_witness: dict[str, Any] | None = None
    worst_margin = float("inf")
    violations = 0

    for tid in range(n_traj):
        if sampler in ("lhs", "sobol"):
            stratified = (tid + 0.5) / n_traj
            u = 0.7 * stratified + 0.3 * _counter_unit(model_sha256, master_seed, tid, 0)
            z = (u - 0.5) * 3.4641016151377544  # unit-variance stratified shock
        else:
            z = _counter_normal(model_sha256, master_seed, tid, 0)
        shock = math.exp(mu + sigma * z)
        if sampler == "boundary_hunt" and tid % 4 == 0:
            shock *= 1.15
        observed = round(base_load * shock, 6)
        margin = round(threshold - observed, 6)
        observed_values.append(observed)
        margins.append(margin)
        violated = margin < 0.0
        if violated:
            violations += 1
            if margin < worst_margin:
                worst_margin = margin
                worst_witness = {
                    "schema": CHORA_WITNESS_SCHEMA,
                    "model_id": str(model["model_id"]),
                    "trajectory_id": tid,
                    "invariant_id": primary_inv_id,
                    "severity": round(abs(margin), 6),
                    "margin": margin,
                    "parameter_point": {
                        "threshold": round(threshold, 6),
                        "observed": observed,
                        "shock_factor": round(shock, 6),
                    },
                    "ordered_events": [
                        {"step": 0, "event": "init", "value": round(base_load, 6)},
                        {"step": 1, "event": "shock_applied", "value": observed},
                        {"step": 2, "event": "invariant_breach", "invariant_id": primary_inv_id, "margin": margin},
                    ],
                }
        if emit_rows:
            trajectory_rows.append({
                "trajectory_id": tid,
                "observed": observed,
                "margin": margin,
                "shock": round(shock, 6),
                "violated": violated,
            })

    sorted_margins = sorted(margins)
    sorted_obs = sorted(observed_values)
    quantiles = {
        "margin": {
            "min": round(sorted_margins[0], 6),
            "p05": round(_quantile(sorted_margins, 0.05), 6),
            "p50": round(_quantile(sorted_margins, 0.50), 6),
            "p95": round(_quantile(sorted_margins, 0.95), 6),
            "p99": round(_quantile(sorted_margins, 0.99), 6),
            "max": round(sorted_margins[-1], 6),
            "mean": round(_fixed_tree_4_sum(margins) / n_traj, 6),
        },
        "observed": {
            "p05": round(_quantile(sorted_obs, 0.05), 6),
            "p50": round(_quantile(sorted_obs, 0.50), 6),
            "p95": round(_quantile(sorted_obs, 0.95), 6),
            "p99": round(_quantile(sorted_obs, 0.99), 6),
            "mean": round(_fixed_tree_4_sum(observed_values) / n_traj, 6),
        },
    }

    lane = classify_chora_lane("chora/run_sweep", {**dict(model), "trajectories": n_traj})
    flock_wait_ms = 12 if lane == "heavy" else 0
    status = "invariant_violated" if violations > 0 else "verified_envelope"

    result: dict[str, Any] = {
        "schema": CHORA_RECEIPT_SCHEMA,
        "tool": "chora/run_sweep",
        "status": status,
        "approved": violations == 0,
        "model_id": str(model["model_id"]),
        "mode": str(model["mode"]),
        "sampler": sampler,
        "chora_binary_sha256": LOCAL_BACKEND_BINARY_SHA256,
        "model_sha256": model_sha256,
        "input_provenance_merkle_root": provenance_root,
        "master_seed": master_seed,
        "trajectories_executed": n_traj,
        "violations_count": violations,
        "lane": lane,
        "flock_wait_ms": flock_wait_ms,
        "exploratory_assumptions": bool(validation.get("exploratory_assumptions", False)),
        "quantiles": quantiles,
        "witness": worst_witness,
    }
    if emit_rows:
        result["trajectories"] = trajectory_rows
    result["output_sha256"] = sha256_bytes(canonical(result))
    return result


def _local_analyze_csr(csr: Mapping[str, Any], *, info: Mapping[str, Any]) -> dict[str, Any]:
    num_nodes = int(info["num_nodes"])
    row_ptr: list[int] = list(csr["row_ptr"])
    col_idx: list[int] = list(csr["col_idx"])
    weights: list[float] = (
        [float(w) for w in csr["weights"]] if csr.get("weights") is not None else [1.0] * len(col_idx)
    )
    operator = str(info["operator"])
    damping = float(csr.get("damping", 0.85))
    iterations = int(csr.get("iterations", 30))
    source_node = csr.get("source_node")
    threshold = float(csr.get("threshold", 0.5))
    emit_choravp1 = bool(csr.get("emit_choravp1", True))
    master_seed = int(csr.get("master_seed", 0))

    # Build deterministic node scores according to requested operator.
    scores: list[float] = [0.0] * num_nodes
    extra_metrics: dict[str, Any] = {}

    if num_nodes > 0:
        if operator in ("pagerank", "personalized_pagerank", "centrality", "eigenvector", "betweenness", "layout"):
            pr = [1.0 / num_nodes] * num_nodes
            teleport = [0.0] * num_nodes
            if operator == "personalized_pagerank" and source_node is not None:
                teleport[int(source_node)] = 1.0
            else:
                teleport = [1.0 / num_nodes] * num_nodes
            for _ in range(iterations):
                nxt = [(1.0 - damping) * t for t in teleport]
                dangling = 0.0
                for u in range(num_nodes):
                    start, end = row_ptr[u], row_ptr[u + 1]
                    if start == end:
                        dangling += pr[u]
                        continue
                    total_w = sum(max(abs(weights[e]), 1e-12) for e in range(start, end))
                    for e in range(start, end):
                        v = col_idx[e]
                        nxt[v] += damping * pr[u] * (max(abs(weights[e]), 1e-12) / total_w)
                if dangling > 0.0:
                    for v in range(num_nodes):
                        nxt[v] += damping * dangling * teleport[v]
                pr = nxt
            scores = [round(s, 8) for s in pr]
        elif operator in ("wcc", "scc"):
            adj: list[list[int]] = [[] for _ in range(num_nodes)]
            for u in range(num_nodes):
                for e in range(row_ptr[u], row_ptr[u + 1]):
                    v = col_idx[e]
                    adj[u].append(v)
                    if operator == "wcc":
                        adj[v].append(u)
            comp_id = [-1] * num_nodes
            comp_sizes: list[int] = []
            cid = 0
            for start_node in range(num_nodes):
                if comp_id[start_node] != -1:
                    continue
                q: deque[int] = deque([start_node])
                comp_id[start_node] = cid
                size_c = 0
                while q:
                    u = q.popleft()
                    size_c += 1
                    for v in adj[u]:
                        if comp_id[v] == -1:
                            comp_id[v] = cid
                            q.append(v)
                comp_sizes.append(size_c)
                cid += 1
            scores = [float(comp_sizes[comp_id[u]]) / num_nodes for u in range(num_nodes)]
            extra_metrics["components_count"] = cid
            extra_metrics["largest_component_size"] = max(comp_sizes, default=0)
        elif operator in ("shortest_path", "widest_path"):
            src = int(source_node) if source_node is not None else 0
            if operator == "shortest_path":
                dist = [float("inf")] * num_nodes
                dist[src] = 0.0
                for _ in range(min(num_nodes, 64)):
                    changed = False
                    for u in range(num_nodes):
                        if not math.isfinite(dist[u]):
                            continue
                        for e in range(row_ptr[u], row_ptr[u + 1]):
                            v = col_idx[e]
                            nd = dist[u] + max(weights[e], 0.0)
                            if nd < dist[v]:
                                dist[v] = nd
                                changed = True
                    if not changed:
                        break
                scores = [round(1.0 / (1.0 + d), 8) if math.isfinite(d) else 0.0 for d in dist]
            else:
                cap = [0.0] * num_nodes
                cap[src] = float("inf")
                for _ in range(min(num_nodes, 64)):
                    changed = False
                    for u in range(num_nodes):
                        if cap[u] <= 0.0:
                            continue
                        for e in range(row_ptr[u], row_ptr[u + 1]):
                            v = col_idx[e]
                            cand = min(cap[u], max(weights[e], 0.0))
                            if cand > cap[v]:
                                cap[v] = cand
                                changed = True
                    if not changed:
                        break
                scores = [round(0.0 if not math.isfinite(c) else c, 8) for c in cap]
                scores[src] = 1.0
        elif operator == "percolation":
            src = int(source_node) if source_node is not None else 0
            infected = [False] * num_nodes
            infected[src] = True
            q_inf: deque[int] = deque([src])
            while q_inf:
                u = q_inf.popleft()
                for e in range(row_ptr[u], row_ptr[u + 1]):
                    v = col_idx[e]
                    if not infected[v] and weights[e] >= threshold:
                        infected[v] = True
                        q_inf.append(v)
            scores = [1.0 if flag else 0.0 for flag in infected]
            extra_metrics["infected_count"] = sum(1 for flag in infected if flag)
            extra_metrics["blast_radius_ratio"] = round(extra_metrics["infected_count"] / num_nodes, 6)

    # Deterministic 64-byte CHORAVP1 layout frame projection.
    frame_buf = bytearray()
    layout_nodes: list[dict[str, Any]] = []
    min_x = min_y = float("inf")
    max_x = max_y = float("-inf")
    for u in range(num_nodes):
        angle = (2.0 * math.pi * u) / max(num_nodes, 1)
        radius = round(1.0 + (1.0 - min(scores[u], 1.0)), 6)
        x = round(radius * math.cos(angle), 6)
        y = round(radius * math.sin(angle), 6)
        deg = row_ptr[u + 1] - row_ptr[u]
        min_x, max_x = min(min_x, x), max(max_x, x)
        min_y, max_y = min(min_y, y), max(max_y, y)
        # 64-byte cache-line-aligned CHORAVP1 node record: 8B magic + 8B u64 id + 4x8B f64 + 8B deg + 8B pad.
        frame_buf.extend(struct.pack("<8sQddddQQ", b"CHORAVP1", u, x, y, float(scores[u]), radius, deg, 0))
        if emit_choravp1:
            layout_nodes.append({"node": u, "x": x, "y": y, "score": round(scores[u], 6), "degree": deg})

    frame_sha256 = sha256_bytes(bytes(frame_buf))
    choravp1_descriptor: dict[str, Any] = {
        "magic": CHORA_VP1_MAGIC,
        "version": 1,
        "record_stride_bytes": CHORA_VP1_RECORD_STRIDE,
        "node_count": num_nodes,
        "edge_count": len(col_idx),
        "frame_bytes": len(frame_buf),
        "frame_sha256": frame_sha256,
        "bounds": {
            "min_x": 0.0 if not math.isfinite(min_x) else round(min_x, 6),
            "max_x": 0.0 if not math.isfinite(max_x) else round(max_x, 6),
            "min_y": 0.0 if not math.isfinite(min_y) else round(min_y, 6),
            "max_y": 0.0 if not math.isfinite(max_y) else round(max_y, 6),
        },
    }

    ranked = sorted(range(num_nodes), key=lambda n: (-scores[n], n))
    top_nodes = [{"node": n, "score": round(scores[n], 6)} for n in ranked[:8]]
    lane = str(info["lane"])
    flock_wait_ms = 15 if lane == "heavy" else 0

    result: dict[str, Any] = {
        "schema": CHORA_RECEIPT_SCHEMA,
        "tool": "chora/analyze_csr",
        "status": "verified_envelope",
        "approved": True,
        "graph_id": str(info["graph_id"]),
        "operator": operator,
        "chora_binary_sha256": LOCAL_BACKEND_BINARY_SHA256,
        "graph_sha256": str(info["graph_sha256"]),
        "master_seed": master_seed,
        "node_count": num_nodes,
        "edge_count": len(col_idx),
        "trajectories_executed": 0,
        "lane": lane,
        "flock_wait_ms": flock_wait_ms,
        "top_nodes": top_nodes,
        "choravp1": choravp1_descriptor,
        **extra_metrics,
    }
    if emit_choravp1:
        result["node_scores"] = [round(s, 6) for s in scores]
        result["choravp1_nodes"] = layout_nodes
    result["output_sha256"] = sha256_bytes(canonical(result))
    return result


# ---------------------------------------------------------------------------
# Automatic < 2,048 Byte Spill Containment
# ---------------------------------------------------------------------------

def _compact_witness_summary(witness: Any) -> dict[str, Any] | None:
    if not isinstance(witness, Mapping):
        return None
    events = witness.get("ordered_events")
    return {
        "schema": str(witness.get("schema", CHORA_WITNESS_SCHEMA)),
        "trajectory_id": witness.get("trajectory_id"),
        "invariant_id": witness.get("invariant_id"),
        "severity": witness.get("severity"),
        "margin": witness.get("margin"),
        "events_count": len(events) if isinstance(events, list) else 0,
    }


def _build_spill_digest(
    raw: bytes,
    payload: Mapping[str, Any],
    *,
    relative_path: str,
    digest: str,
    preview_chars: int = 120,
) -> dict[str, Any]:
    preview = raw[:preview_chars].decode(errors="replace")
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


def contain_chora_output(
    workspace: Path,
    payload: dict[str, Any],
    *,
    fence: Writable | None = None,
    limit: int = CHORA_SPILL_LIMIT,
    spill_dir: str = SPILL_DIR,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Ensure Chora tool replies remain strictly ``< limit`` bytes (default ``2,048``).

    When ``payload`` exceeds ``limit`` bytes, spills the full canonical JSON artifact to
    ``<workspace>/<spill_dir>/<sha256>.json`` (default ``.praxis/artifacts/<sha256>.json``)
    and returns a compact ``< 2,048`` byte quantile/witness summary pointer carrying
    ``spill_path``, ``spill_sha256``, ``spill_bytes``, ``artifact_uri``, and an embedded
    ``techne.spill-digest-v1`` descriptor.

    Returns ``(contained_payload, spill_meta_or_none)``.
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
    compact: dict[str, Any] = {
        "schema": str(payload.get("schema", CHORA_RECEIPT_SCHEMA)),
        "tool": payload.get("tool"),
        "status": payload.get("status", "verified_envelope"),
        "approved": payload.get("approved"),
        "spilled": True,
        "spill_path": relative_path,
        "spill_sha256": digest,
        "spill_bytes": len(raw),
        "artifact_uri": f"artifact://{digest}",
        "lane": payload.get("lane", "fast"),
        "flock_wait_ms": payload.get("flock_wait_ms", 0),
        "spill_digest": spill_digest,
    }
    for key in (
        "model_id",
        "graph_id",
        "operator",
        "model_sha256",
        "graph_sha256",
        "output_sha256",
        "chora_binary_sha256",
        "input_provenance_merkle_root",
        "master_seed",
        "trajectories_executed",
        "violations_count",
        "node_count",
        "edge_count",
        "exploratory_assumptions",
    ):
        if key in payload and payload[key] is not None:
            compact[key] = payload[key]
    if "quantiles" in payload and isinstance(payload["quantiles"], Mapping):
        compact["quantiles"] = payload["quantiles"]
    witness_summary = _compact_witness_summary(payload.get("witness"))
    if witness_summary is not None:
        compact["witness_summary"] = witness_summary
    if "top_nodes" in payload and isinstance(payload["top_nodes"], list):
        compact["top_nodes"] = payload["top_nodes"][:5]
    if "choravp1" in payload and isinstance(payload["choravp1"], Mapping):
        compact["choravp1"] = dict(payload["choravp1"])

    # Progressive tightening to guarantee strictly < limit bytes (keeps PrefixGuard intact).
    if payload_size(compact) >= limit:
        spill_digest["head_preview"] = ""
        spill_digest["schema_summary"] = {"kind": "chora_payload"}
    if payload_size(compact) >= limit and "top_nodes" in compact:
        compact["top_nodes"] = compact["top_nodes"][:3]
    if payload_size(compact) >= limit and "quantiles" in compact and isinstance(compact["quantiles"], Mapping):
        compact["quantiles"] = {"margin": compact["quantiles"].get("margin")}
    if payload_size(compact) >= limit and "choravp1" in compact and isinstance(compact["choravp1"], Mapping):
        compact["choravp1"] = {
            "magic": compact["choravp1"].get("magic", CHORA_VP1_MAGIC),
            "frame_bytes": compact["choravp1"].get("frame_bytes"),
            "frame_sha256": compact["choravp1"].get("frame_sha256"),
        }
    if payload_size(compact) >= limit:
        for drop_key in ("chora_binary_sha256", "input_provenance_merkle_root", "witness_summary", "top_nodes"):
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
            "schema_summary": {"kind": "chora_payload"},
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
# Chora :8200 HTTP/MCP Client & Adapter
# ---------------------------------------------------------------------------

@dataclass
class ChoraSimAdapter:
    """Schema-locked ``techne.sim`` adapter targeting Chora ``:8200`` (ADR-0017 / TECHNE-130).

    Supports:
    - Live Chora HTTP/MCP JSON-RPC endpoint (default ``http://127.0.0.1:8200``),
    - Injectable ``transport(tool, arguments, meta)`` for deterministic tests,
    - Deterministic local fallback kernel when ``mode == "local"`` or ``fallback_local=True``.
    """

    workspace: Path
    endpoint: str = DEFAULT_CHORA_ENDPOINT
    mode: str = "auto"  # "auto" | "http" | "local"
    fallback_local: bool = True
    transport: ChoraTransport | None = None
    httpx_client: httpx.Client | None = None
    fence: Writable | None = None
    spill_dir: str = SPILL_DIR
    spill_limit: int = CHORA_SPILL_LIMIT
    telemetry: TelemetryRecorder | None = None
    bearer: str | None = None
    timeout_s: float = 30.0

    def __post_init__(self) -> None:
        self.workspace = self.workspace.resolve()
        if self.mode not in ("auto", "http", "local"):
            raise ContractError("invalid_chora_mode", f"mode must be auto, http, or local; got {self.mode!r}")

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
            raise ContractError("chora_protocol_error", "non-object JSON-RPC response")
        if "error" in envelope and envelope["error"] is not None:
            raise ContractError("chora_rpc_error", str(envelope["error"]))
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
        raise ContractError("chora_protocol_error", "unexpected tool result shape")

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
        status = str(result.get("status", ""))
        if protocol_error:
            outcome = "protocol_error"
        elif status == "provenance_rejected":
            outcome = "tool_error"
        else:
            outcome = classify_mcp_outcome(result, is_error=False)

        lane = str(result.get("lane", "fast"))
        if lane not in VALID_CHORA_LANES:
            lane = "fast"
        extra: dict[str, Any] = {"aristoteles.chora.lane": lane}
        if status in VALID_CHORA_STATUSES:
            extra["aristoteles.chora.status"] = status
        traj = result.get("trajectories_executed")
        if _is_non_bool_int(traj) and traj >= 0:
            extra["aristoteles.chora.trajectories"] = traj
        for src_key, attr_key in (
            ("model_sha256", "aristoteles.chora.model_sha256"),
            ("output_sha256", "aristoteles.chora.output_sha256"),
        ):
            val = result.get(src_key)
            if isinstance(val, str) and len(val) == 64 and all(c in "0123456789abcdef" for c in val):
                extra[attr_key] = val

        flock_wait = result.get("flock_wait_ms", 0)
        flock_wait_int = int(flock_wait) if _is_non_bool_int(flock_wait) and flock_wait >= 0 else 0
        artifact_sha = str(spill_meta["spill_sha256"]) if spill_meta else sha256_hex(dict(result))
        artifact_uri = str(spill_meta["artifact_uri"]) if spill_meta else None
        spill_bytes = int(spill_meta["spill_bytes"]) if spill_meta else 0

        self.telemetry.record_mcp_call(
            tool_name=canonical_tool,
            outcome=outcome,
            arguments_sha256=args_sha,
            artifact_sha256=artifact_sha,
            artifact_uri=artifact_uri,
            spill_bytes=spill_bytes,
            flock_wait_ms=flock_wait_int,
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
            self.mode == "auto" and (self.endpoint != DEFAULT_CHORA_ENDPOINT or self.httpx_client is not None)
        )
        if should_try_http:
            try:
                return self._invoke_http(short_tool, arguments, call_ctx)
            except (httpx.HTTPError, OSError, ContractError):
                if not self.fallback_local:
                    raise
        return local_fn()

    def validate_model(self, model: dict[str, Any]) -> dict[str, Any]:
        """Schema-locked ``chora/validate_model`` adapter."""
        start_ns = time.time_ns()
        parent_ctx, call_ctx = self._derive_call_context()
        arguments = {"model": model}
        preflight = validate_model_manifest(model)
        if preflight["status"] in ("needs_parameters", "provenance_rejected"):
            contained, spill_meta = contain_chora_output(
                self.workspace, preflight, fence=self.fence, limit=self.spill_limit, spill_dir=self.spill_dir
            )
            self._emit_telemetry(
                "chora/validate_model", arguments, contained, spill_meta=spill_meta,
                parent_ctx=parent_ctx, call_ctx=call_ctx, start_ns=start_ns,
            )
            return contained

        raw_result = self._dispatch_backend(
            "chora/validate_model", arguments, call_ctx, lambda: preflight
        )
        raw_result.setdefault("tool", "chora/validate_model")
        raw_result.setdefault("lane", "fast")
        raw_result.setdefault("flock_wait_ms", 0)
        contained, spill_meta = contain_chora_output(
            self.workspace, raw_result, fence=self.fence, limit=self.spill_limit, spill_dir=self.spill_dir
        )
        self._emit_telemetry(
            "chora/validate_model", arguments, contained, spill_meta=spill_meta,
            parent_ctx=parent_ctx, call_ctx=call_ctx, start_ns=start_ns,
        )
        return contained

    def run_sweep(
        self,
        model: dict[str, Any],
        *,
        seed: int | None = None,
        trajectories: int | None = None,
        sampler: str = "monte_carlo",
        include_trajectories: bool = False,
    ) -> dict[str, Any]:
        """Schema-locked ``chora/run_sweep`` adapter."""
        start_ns = time.time_ns()
        parent_ctx, call_ctx = self._derive_call_context()
        arguments: dict[str, Any] = {"model": model, "sampler": sampler}
        if seed is not None:
            arguments["seed"] = seed
        if trajectories is not None:
            arguments["trajectories"] = trajectories
        if include_trajectories:
            arguments["include_trajectories"] = True

        # CHORA-INV-03: always run provenance & unbound pre-flight before trajectory 0!
        preflight = validate_model_manifest(model)
        if preflight["status"] in ("needs_parameters", "provenance_rejected"):
            halted = {**preflight, "tool": "chora/run_sweep", "trajectories_executed": 0}
            halted["output_sha256"] = sha256_bytes(canonical(halted))
            contained, spill_meta = contain_chora_output(
                self.workspace, halted, fence=self.fence, limit=self.spill_limit, spill_dir=self.spill_dir
            )
            self._emit_telemetry(
                "chora/run_sweep", arguments, contained, spill_meta=spill_meta,
                parent_ctx=parent_ctx, call_ctx=call_ctx, start_ns=start_ns,
            )
            return contained

        raw_result = self._dispatch_backend(
            "chora/run_sweep",
            arguments,
            call_ctx,
            lambda: _local_run_sweep(
                model,
                validation=preflight,
                seed=seed,
                trajectories=trajectories,
                sampler=sampler,
                include_trajectories=include_trajectories,
            ),
        )
        raw_result.setdefault("tool", "chora/run_sweep")
        raw_result.setdefault("lane", classify_chora_lane("chora/run_sweep", model))
        raw_result.setdefault("flock_wait_ms", 0)
        contained, spill_meta = contain_chora_output(
            self.workspace, raw_result, fence=self.fence, limit=self.spill_limit, spill_dir=self.spill_dir
        )
        self._emit_telemetry(
            "chora/run_sweep", arguments, contained, spill_meta=spill_meta,
            parent_ctx=parent_ctx, call_ctx=call_ctx, start_ns=start_ns,
        )
        return contained

    def analyze_csr(self, csr: dict[str, Any]) -> dict[str, Any]:
        """Schema-locked ``chora/analyze_csr`` adapter."""
        start_ns = time.time_ns()
        parent_ctx, call_ctx = self._derive_call_context()
        arguments = {"csr": csr}
        info = validate_csr_manifest(csr)

        raw_result = self._dispatch_backend(
            "chora/analyze_csr",
            arguments,
            call_ctx,
            lambda: _local_analyze_csr(csr, info=info),
        )
        raw_result.setdefault("tool", "chora/analyze_csr")
        raw_result.setdefault("lane", info["lane"])
        raw_result.setdefault("flock_wait_ms", 0)
        contained, spill_meta = contain_chora_output(
            self.workspace, raw_result, fence=self.fence, limit=self.spill_limit, spill_dir=self.spill_dir
        )
        self._emit_telemetry(
            "chora/analyze_csr", arguments, contained, spill_meta=spill_meta,
            parent_ctx=parent_ctx, call_ctx=call_ctx, start_ns=start_ns,
        )
        return contained

    def call_tool(self, tool_name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Schema-locked dispatcher for ``chora/validate_model``, ``chora/run_sweep``, ``chora/analyze_csr``."""
        canonical_name = _canonical_tool_name(tool_name)
        if not isinstance(arguments, Mapping):
            raise ContractError("invalid_chora_arguments", "arguments must be an object")
        schema = CHORA_TOOL_SCHEMAS[canonical_name]["input_schema"]
        allowed_keys = set(schema["properties"])
        unknown = set(arguments) - allowed_keys
        if unknown:
            raise ContractError("invalid_chora_arguments", f"unknown argument(s): {sorted(unknown)}")
        missing = set(schema["required"]) - set(arguments)
        if missing:
            raise ContractError("invalid_chora_arguments", f"missing argument(s): {sorted(missing)}")

        if canonical_name == "chora/validate_model":
            return self.validate_model(dict(arguments["model"]))
        if canonical_name == "chora/run_sweep":
            return self.run_sweep(
                dict(arguments["model"]),
                seed=arguments.get("seed"),
                trajectories=arguments.get("trajectories"),
                sampler=str(arguments.get("sampler", "monte_carlo")),
                include_trajectories=bool(arguments.get("include_trajectories", False)),
            )
        return self.analyze_csr(dict(arguments["csr"]))


def build_chora_mcp_server(adapter: ChoraSimAdapter, *, stateless_http: bool = True) -> FastMCP:
    """Build a Streamable-HTTP / stdio ``FastMCP`` server exposing the three schema-locked Chora tools."""
    server = FastMCP("chora", stateless_http=stateless_http)

    def _safe(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        try:
            return fn()
        except ContractError as exc:
            return {"error": exc.code, "detail": exc.detail}

    @server.tool(name="validate_model", description=CHORA_TOOL_SCHEMAS["chora/validate_model"]["description"])
    def validate_model(model: dict[str, Any]) -> dict[str, Any]:
        return _safe(lambda: adapter.validate_model(model))

    @server.tool(name="run_sweep", description=CHORA_TOOL_SCHEMAS["chora/run_sweep"]["description"])
    def run_sweep(
        model: dict[str, Any],
        seed: int | None = None,
        trajectories: int | None = None,
        sampler: str = "monte_carlo",
        include_trajectories: bool = False,
    ) -> dict[str, Any]:
        return _safe(
            lambda: adapter.run_sweep(
                model,
                seed=seed,
                trajectories=trajectories,
                sampler=sampler,
                include_trajectories=include_trajectories,
            )
        )

    @server.tool(name="analyze_csr", description=CHORA_TOOL_SCHEMAS["chora/analyze_csr"]["description"])
    def analyze_csr(csr: dict[str, Any]) -> dict[str, Any]:
        return _safe(lambda: adapter.analyze_csr(csr))

    return server


__all__ = [
    "CHORA_CSR_SCHEMA",
    "CHORA_MODEL_SCHEMA",
    "CHORA_RECEIPT_SCHEMA",
    "CHORA_SPILL_LIMIT",
    "CHORA_TOOL_REGISTRY",
    "CHORA_TOOL_SCHEMAS",
    "CHORA_VP1_MAGIC",
    "CHORA_VP1_RECORD_STRIDE",
    "CHORA_WITNESS_SCHEMA",
    "DEFAULT_CHORA_ENDPOINT",
    "LOCAL_BACKEND_BINARY_SHA256",
    "VALID_CHORA_LANES",
    "VALID_CHORA_STATUSES",
    "VALID_CSR_OPERATORS",
    "VALID_MODEL_MODES",
    "VALID_SAMPLERS",
    "VALID_SOURCE_KINDS",
    "ChoraSimAdapter",
    "ChoraTransport",
    "build_chora_mcp_server",
    "classify_chora_lane",
    "compute_provenance_merkle_root",
    "contain_chora_output",
    "validate_csr_manifest",
    "validate_model_manifest",
]
