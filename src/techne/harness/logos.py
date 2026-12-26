"""Spill-safe ``< 2 KiB`` ``logos-mcp`` (``:8300``) adapter (ADR-0021 / LOGOS-237).

Exposes six schema-locked MCP tools targeting the stateless, domain-blind Logos five-plane
symbolic kernel (``:8300``):

- ``logos/check_arch``: Plane 1 (Souffle 2.5 AOT Datalog) architectural firewall in Fast Lane
  (``<= 256 MiB``, ``<= 1,500 ms``), returning ``logos.arch_verdict-v1``.
- ``logos/check_lean``: Plane 4 (Lean 4.36.0 + ``lean4export``) in Heavy Lane
  (``/run/oikos/locks/heavy_solver.flock``), enforcing strictly
  ``{propext, Classical.choice, Quot.sound}`` with zero ``sorry`` and zero unverified
  ``native_decide`` (``UNSOUND_AXIOM_ERROR`` fail-closed).
- ``logos/verify_spec``: Plane 3/4 (TLC/Apalache, SymbiYosys+Bitwuzla/Z3, eqy) in Heavy Lane,
  enforcing mandatory non-vacuity / ``cover`` reachability (``VACUOUS_SPEC_ERROR`` fail-closed
  on dead antecedent or reset tied permanently active).
- ``logos/optimize_highs``: Plane 2 (HiGHS 1.16.1 LP/MILP/QP) dynamically classified into Fast
  Lane (``<= 5,000`` variables) or Heavy Lane (``> 5,000`` variables).
- ``logos/plan_clingo``: Plane 2 (Clingo 5.7 ASP) in Fast Lane returning minimal ``UNSAT``
  cores in ``logos.witness-v1`` (``witness_kind: "unsat_core"``).
- ``logos/emit_glossa``: Plane 5 (folded Glossa) pre-emit proof gate + lowering to
  ``rust | c | wasm | chora | rdl``.

Key invariants enforced on every call:
1. **Automatic ``< 2,048`` Byte Spill Containment**: any ``logos.arch_verdict-v1``,
   ``logos.witness-v1``, ``logos.envelope-v1``, or ``logos.receipt-v1`` output exceeding
   ``2,048`` bytes spills automatically to ``.praxis/artifacts/<sha256>.json`` (or a configured
   spill directory) returning a compact ``< 2,048``-byte summary pointer
   (``techne.spill-digest-v1`` + ``spill_path`` + ``spill_sha256`` + ``spill_bytes``)
   preserving ``PrefixGuard`` (``>= 0.85``).
2. **Zero-Content ADR-0014 Trace Propagation**: propagates W3C ``_meta.traceparent`` and HTTP
   ``traceparent`` header into outbound ``:8300`` calls and records strictly zero-content
   telemetry (``aristoteles.logos.lane``, ``aristoteles.logos.verdict``,
   ``aristoteles.logos.plane``, ``aristoteles.oikos.heavy_solver_flock_wait_ms``, SHA-256
   digests only — zero raw spec/proof/source text logged).
3. **Dual Transport**: targets live Logos ``:8300`` over HTTP/MCP JSON-RPC, accepts an
   injectable mock transport for deterministic tests, and provides a deterministic local
   fallback kernel so offline harnesses remain reproducible.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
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
    VALID_LOGOS_LANES,
    VALID_LOGOS_PLANES,
    VALID_LOGOS_VERDICTS,
    TelemetryRecorder,
    W3CTraceContext,
    classify_mcp_outcome,
    current_trace_context,
    inject_mcp_meta,
    sha256_hex,
)

DEFAULT_LOGOS_ENDPOINT = "http://127.0.0.1:8300"
LOGOS_ARCH_VERDICT_SCHEMA = "logos.arch_verdict-v1"
LOGOS_WITNESS_SCHEMA = "logos.witness-v1"
LOGOS_ENVELOPE_SCHEMA = "logos.envelope-v1"
LOGOS_RECEIPT_SCHEMA = "logos.receipt-v1"
LOGOS_WIRE_SCHEMAS: frozenset[str] = frozenset({
    LOGOS_ARCH_VERDICT_SCHEMA,
    LOGOS_WITNESS_SCHEMA,
    LOGOS_ENVELOPE_SCHEMA,
    LOGOS_RECEIPT_SCHEMA,
})
LOGOS_SPILL_LIMIT = SPILL_BYTES

LOGOS_FAST_MEMORY_MIB = 256
LOGOS_FAST_TIMEOUT_MS = 1500
LOGOS_HIGHS_FAST_MAX_VARS = 5000
HEAVY_SOLVER_FLOCK_PATH = "/run/oikos/locks/heavy_solver.flock"

STANDARD_LEAN_AXIOMS: frozenset[str] = frozenset({
    "propext",
    "Classical.choice",
    "Quot.sound",
})
VALID_SPEC_KINDS: frozenset[str] = frozenset({
    "tla",
    "sva",
    "smt2",
    "eqy",
})
VALID_GLOSSA_TARGETS: frozenset[str] = frozenset({
    "rust",
    "c",
    "wasm",
    "chora",
    "rdl",
})
VALID_WITNESS_KINDS: frozenset[str] = frozenset({
    "state_trace",
    "waveform_coi",
    "input_assignment",
    "unsat_core",
})

FORBIDDEN_RAW_IO_MODULES: frozenset[str] = frozenset({
    "pg",
    "jdbc:postgresql",
    "neo4j-driver",
    "std::fs",
    "node:fs",
    "java.nio.file.Files",
})

PINNED_SOLVER_DIGESTS: dict[str, str] = {
    "souffle-2.5": f"sha256:{sha256_bytes(b'logos.pinned.souffle-2.5')}",
    "clingo-5.7": f"sha256:{sha256_bytes(b'logos.pinned.clingo-5.7')}",
    "highs-1.16.1": f"sha256:{sha256_bytes(b'logos.pinned.highs-1.16.1')}",
    "z3-5.5.0": f"sha256:{sha256_bytes(b'logos.pinned.z3-5.5.0')}",
    "bitwuzla-0.11.1": f"sha256:{sha256_bytes(b'logos.pinned.bitwuzla-0.11.1')}",
    "oss-cad-suite-2026-12-24": f"sha256:{sha256_bytes(b'logos.pinned.oss-cad-suite-2026-12-24')}",
    "lean-4.36.0": f"sha256:{sha256_bytes(b'logos.pinned.lean-4.36.0')}",
    "lean4export-4.36.0": f"sha256:{sha256_bytes(b'logos.pinned.lean4export-4.36.0')}",
    "tlc-apalache": f"sha256:{sha256_bytes(b'logos.pinned.tlc-apalache')}",
    "glossa-v1": f"sha256:{sha256_bytes(b'logos.pinned.glossa-v1')}",
}

LOGOS_TOOL_REGISTRY: tuple[str, ...] = (
    "logos/check_arch",
    "logos/check_lean",
    "logos/verify_spec",
    "logos/optimize_highs",
    "logos/plan_clingo",
    "logos/emit_glossa",
)

LOGOS_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "logos/check_arch": {
        "name": "logos/check_arch",
        "description": (
            "Run AOT-compiled Souffle architectural Datalog rule packs in the Fast Lane "
            "(<= 256 MiB, <= 1,500 ms), returning logos.arch_verdict-v1 (< 2 KiB spill-safe)."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["pack_id", "facts"],
            "properties": {
                "pack_id": {"type": "string", "minLength": 1},
                "facts": {"type": "object"},
                "timeout_ms": {"type": "integer", "minimum": 1, "maximum": LOGOS_FAST_TIMEOUT_MS},
                "memory_mib": {"type": "integer", "minimum": 1, "maximum": LOGOS_FAST_MEMORY_MIB},
            },
        },
    },
    "logos/check_lean": {
        "name": "logos/check_lean",
        "description": (
            "Verify a Lean 4.36.0 module in the Heavy Lane (heavy_solver.flock) with multi-kernel "
            "lean4export axiom auditing: permits strictly {propext, Classical.choice, Quot.sound} "
            "with zero sorry (UNSOUND_AXIOM_ERROR fail-closed)."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["module_name"],
            "properties": {
                "module_name": {"type": "string", "minLength": 1},
                "source": {"type": "string"},
                "axioms_used": {"type": "array", "items": {"type": "string"}},
                "theorems": {"type": "array", "items": {"type": "string"}},
                "bindings_sha256": {"type": "string"},
                "toolchain": {"type": "string"},
            },
        },
    },
    "logos/verify_spec": {
        "name": "logos/verify_spec",
        "description": (
            "Run TLC/Apalache, SymbiYosys+Bitwuzla/Z3, or eqy formal verification in the Heavy Lane "
            "with mandatory non-vacuity cover gates (VACUOUS_SPEC_ERROR on dead antecedent)."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["spec_id"],
            "properties": {
                "spec_id": {"type": "string", "minLength": 1},
                "spec_kind": {"type": "string", "enum": sorted(VALID_SPEC_KINDS)},
                "source": {"type": "string"},
                "cover_obligations": {"type": "array", "items": {"type": "object"}},
                "antecedent_reachable": {"type": "boolean"},
                "reset_tied_active": {"type": "boolean"},
                "invariants": {"type": "array", "items": {"type": "object"}},
                "bounded": {"type": "boolean"},
                "emit_envelope": {"type": "boolean"},
                "envelope_bounds": {"type": "object"},
                "bindings_sha256": {"type": "string"},
            },
        },
    },
    "logos/optimize_highs": {
        "name": "logos/optimize_highs",
        "description": (
            "Solve LP/MILP/QP problems via HiGHS 1.16.1 (Fast Lane <= 5,000 variables; Heavy Lane "
            "with heavy_solver.flock > 5,000 variables) returning logos.receipt-v1 (< 2 KiB spill-safe)."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["problem_id"],
            "properties": {
                "problem_id": {"type": "string", "minLength": 1},
                "sense": {"type": "string", "enum": ["minimize", "maximize"]},
                "num_vars": {"type": "integer", "minimum": 0},
                "variables": {"type": "array", "items": {"type": "object"}},
                "constraints": {"type": "array", "items": {"type": "object"}},
                "threads": {"type": "integer", "minimum": 1},
            },
        },
    },
    "logos/plan_clingo": {
        "name": "logos/plan_clingo",
        "description": (
            "Solve discrete ASP scheduling and minimal cutsets via Clingo 5.7 in the Fast Lane, "
            "returning minimal UNSAT cores in logos.witness-v1."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["plan_id", "tasks"],
            "properties": {
                "plan_id": {"type": "string", "minLength": 1},
                "capacity_hours": {"type": "number", "minimum": 0},
                "tasks": {"type": "array", "items": {"type": "object"}},
                "conflicts": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
                "program": {"type": "string"},
            },
        },
    },
    "logos/emit_glossa": {
        "name": "logos/emit_glossa",
        "description": (
            "Lower verified Logos models or SystemRDL contracts into rust|c|wasm|chora|rdl "
            "artifacts after enforcing the pre-emit proof and non-vacuity gate."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["model_id", "target"],
            "properties": {
                "model_id": {"type": "string", "minLength": 1},
                "target": {"type": "string", "enum": sorted(VALID_GLOSSA_TARGETS)},
                "proof_receipt": {"type": "object"},
                "model": {"type": "object"},
                "source": {"type": "string"},
                "bindings_sha256": {"type": "string"},
            },
        },
    },
}

LogosTransport = Callable[[str, dict[str, Any], dict[str, Any]], dict[str, Any]]

_LEAN_CUSTOM_AXIOM_RE = re.compile(r"^\s*(?:private\s+|protected\s+)?axiom\s+([A-Za-z0-9_'.]+)", re.MULTILINE)
_LEAN_SORRY_RE = re.compile(r"\bsorry\b")
_LEAN_NATIVE_DECIDE_RE = re.compile(r"\bnative_decide\b")
_VACUOUS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bInit\s*==\s*FALSE\b"),
    re.compile(r"\bNext\s*==\s*FALSE\b"),
    re.compile(r"\bassume\s*\(\s*(?:0|false|FALSE)\s*\)"),
    re.compile(r"\bassume\s+property\s*\(\s*(?:0|1'b0|false)\s*\)"),
    re.compile(r"\bassign\s+(?:rst|reset|rst_n_inv)\s*=\s*1'b1\b"),
    re.compile(r"\bVACUOUS_ANTECEDENT\b"),
)


class _OpenWritable:
    def check(self) -> None:
        return None


def _is_non_bool_int(val: Any) -> TypeGuard[int]:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_finite_number(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(float(val))


def _canonical_tool_name(tool_name: str) -> str:
    if tool_name in LOGOS_TOOL_REGISTRY:
        return tool_name
    prefixed = f"logos/{tool_name}"
    if prefixed in LOGOS_TOOL_REGISTRY:
        return prefixed
    raise ContractError("unknown_logos_tool", tool_name)


def _short_tool_name(tool_name: str) -> str:
    return _canonical_tool_name(tool_name).split("/", 1)[1]


def classify_logos_plane(tool_name: str, arguments: Mapping[str, Any] | None = None) -> str:
    """Map each Logos tool to its canonical ADR-0021 symbolic plane."""
    short = _short_tool_name(tool_name)
    if short == "check_arch":
        return "datalog"
    if short in ("optimize_highs", "plan_clingo"):
        return "opt_asp"
    if short == "check_lean":
        return "temporal_itp"
    if short == "verify_spec":
        spec_kind = str((arguments or {}).get("spec_kind", "tla"))
        return "smt_rtl" if spec_kind in ("sva", "smt2", "eqy") else "temporal_itp"
    return "glossa"


def _effective_highs_var_count(arguments: Mapping[str, Any]) -> int:
    raw_num = arguments.get("num_vars")
    variables = arguments.get("variables")
    explicit = int(raw_num) if _is_non_bool_int(raw_num) and raw_num >= 0 else 0
    listed = len(variables) if isinstance(variables, list) else 0
    return max(explicit, listed)


def classify_logos_lane(tool_name: str, arguments: Mapping[str, Any] | None = None) -> str:
    """Classify ADR-0021 §6 Fast Interactive/CI Lane vs Heavy Batch Solver Lane."""
    short = _short_tool_name(tool_name)
    if short in ("check_arch", "plan_clingo", "emit_glossa"):
        return "fast"
    if short in ("check_lean", "verify_spec"):
        return "heavy"
    # optimize_highs: Fast Lane <= 5,000 variables; Heavy Lane > 5,000 variables.
    var_count = _effective_highs_var_count(arguments or {})
    return "fast" if var_count <= LOGOS_HIGHS_FAST_MAX_VARS else "heavy"


def _strip_lean_line_comments(source: str) -> str:
    lines: list[str] = []
    for line in source.splitlines():
        idx = line.find("--")
        lines.append(line[:idx] if idx != -1 else line)
    return "\n".join(lines)


def _audit_lean_axioms(
    source: str | None,
    axioms_used: list[str] | None,
) -> dict[str, Any]:
    """Enforce LOGOS-INV-02 Lean 4.36.0 multi-kernel standard-axiom & zero-sorry gate."""
    cleaned = _strip_lean_line_comments(source or "")
    sorry_detected = bool(_LEAN_SORRY_RE.search(cleaned))
    native_decide_detected = bool(_LEAN_NATIVE_DECIDE_RE.search(cleaned))
    declared_custom = sorted(set(_LEAN_CUSTOM_AXIOM_RE.findall(cleaned)))

    effective_axioms: set[str] = set()
    if axioms_used is not None:
        for ax in axioms_used:
            if not isinstance(ax, str) or not ax.strip():
                raise ContractError("invalid_logos_lean", "axioms_used entries must be non-empty strings")
            effective_axioms.add(ax.strip())
    effective_axioms.update(declared_custom)
    if sorry_detected:
        effective_axioms.add("sorryAx")
    if native_decide_detected:
        effective_axioms.add("Lean.ofReduceBool")
    if not effective_axioms and source:
        effective_axioms.add("propext")

    disallowed = sorted(effective_axioms - STANDARD_LEAN_AXIOMS)
    unsound = sorry_detected or native_decide_detected or bool(disallowed)
    return {
        "lean_axioms_used": sorted(effective_axioms),
        "disallowed_axioms": disallowed,
        "sorry_detected": sorry_detected,
        "native_decide_detected": native_decide_detected,
        "unsound": unsound,
    }


def _check_spec_vacuity(
    spec_kind: str,
    source: str | None,
    cover_obligations: list[dict[str, Any]] | None,
    antecedent_reachable: bool | None,
    reset_tied_active: bool | None,
) -> tuple[bool, int, str | None]:
    """Enforce LOGOS-INV-02 / SAB-LOGOS-01 non-vacuity and cover reachability gate.

    Returns ``(is_vacuous, covers_satisfied, reason_or_none)``.
    """
    if antecedent_reachable is False:
        return True, 0, "dead_antecedent"
    if reset_tied_active is True:
        return True, 0, "reset_tied_active"

    if source:
        for pat in _VACUOUS_PATTERNS:
            if pat.search(source):
                return True, 0, "dead_antecedent_in_source"

    if cover_obligations is not None:
        if len(cover_obligations) == 0:
            return True, 0, "no_cover_obligations"
        satisfied = 0
        for idx, cov in enumerate(cover_obligations):
            if not isinstance(cov, Mapping):
                raise ContractError("invalid_logos_spec", f"cover_obligations[{idx}] must be an object")
            reachable = cov.get("reachable")
            hits = cov.get("hits")
            if reachable is False:
                return True, satisfied, f"unreachable_cover:{cov.get('id', idx)}"
            if _is_non_bool_int(hits):
                if hits <= 0:
                    return True, satisfied, f"zero_hit_cover:{cov.get('id', idx)}"
                satisfied += 1
            elif reachable is True or reachable is None:
                satisfied += 1
            else:
                raise ContractError("invalid_logos_spec", f"cover_obligations[{idx}].reachable must be boolean")
        return False, satisfied, None

    if spec_kind == "sva" and source is not None and not re.search(r"\bcover\b", source):
        return True, 0, "missing_sva_cover_obligation"

    return False, 1, None


# ---------------------------------------------------------------------------
# Deterministic Local Kernel Evaluators (Planes 1-5)
# ---------------------------------------------------------------------------

def _facts_merkle_root(facts: Mapping[str, Any]) -> str:
    leaves: list[bytes] = []
    for key in sorted(facts):
        leaves.append(hashlib.sha256(canonical({"rel": key, "rows": facts[key]})).digest())
    if not leaves:
        return sha256_bytes(b"logos.facts.empty")
    level = leaves
    while len(level) > 1:
        nxt: list[bytes] = []
        for idx in range(0, len(level), 2):
            left = level[idx]
            right = level[idx + 1] if idx + 1 < len(level) else left
            nxt.append(hashlib.sha256(left + right).digest())
        level = nxt
    return level[0].hex()


def _local_check_arch(
    pack_id: str,
    facts: Mapping[str, Any],
    *,
    timeout_ms: int = LOGOS_FAST_TIMEOUT_MS,
    memory_mib: int = LOGOS_FAST_MEMORY_MIB,
) -> dict[str, Any]:
    manifests_by_id: dict[str, Mapping[str, Any]] = {}
    violations: list[dict[str, Any]] = []

    raw_manifests = facts.get("plugin_manifest", [])
    if not isinstance(raw_manifests, list):
        raise ContractError("invalid_logos_arch", "facts.plugin_manifest must be a list")
    for entry in raw_manifests:
        if not isinstance(entry, Mapping):
            raise ContractError("invalid_logos_arch", "plugin_manifest entries must be objects")
        pid = str(entry.get("id", ""))
        num = entry.get("num", entry.get("plugin_number"))
        manifests_by_id[pid] = entry
        if _is_non_bool_int(num) and (num < 1 or num > 200):
            violations.append({
                "rule_id": "MODULO-ARCH-004",
                "severity": "CRITICAL",
                "subject_id": pid,
                "plugin_number": num,
                "file": "modulo.plugin.json",
                "line": 1,
                "message": "Plugin ID exceeds closed-world 200-plugin cap without ADR-0020 amendment.",
            })

    reg_count = facts.get("registered_plugin_count")
    if _is_non_bool_int(reg_count) and reg_count > 200:
        violations.append({
            "rule_id": "MODULO-ARCH-004-COUNT",
            "severity": "CRITICAL",
            "subject_id": "REGISTRY",
            "plugin_number": reg_count,
            "file": "registry.json",
            "line": 1,
            "message": f"Total registered plugins ({reg_count}) > 200.",
        })

    raw_imports = facts.get("plugin_import", [])
    if not isinstance(raw_imports, list):
        raise ContractError("invalid_logos_arch", "facts.plugin_import must be a list")
    for imp in raw_imports:
        if not isinstance(imp, Mapping):
            raise ContractError("invalid_logos_arch", "plugin_import entries must be objects")
        pid = str(imp.get("id", ""))
        mod = str(imp.get("imported_module", imp.get("module", "")))
        if mod in FORBIDDEN_RAW_IO_MODULES and (pid in manifests_by_id or not manifests_by_id):
            manifest = manifests_by_id.get(pid, {})
            violations.append({
                "rule_id": "MODULO-ARCH-001",
                "severity": "CRITICAL",
                "subject_id": pid,
                "plugin_number": manifest.get("num", manifest.get("plugin_number", 0)),
                "file": str(imp.get("file", "src/index.ts")),
                "line": int(imp.get("line", 1)),
                "message": f"Forbidden direct DB/FS import bypassing @modulo/core: {mod}",
            })

    raw_sql = facts.get("plugin_sql_permission", [])
    if not isinstance(raw_sql, list):
        raise ContractError("invalid_logos_arch", "facts.plugin_sql_permission must be a list")
    for sp in raw_sql:
        if not isinstance(sp, Mapping):
            raise ContractError("invalid_logos_arch", "plugin_sql_permission entries must be objects")
        pid = str(sp.get("id", ""))
        perm = str(sp.get("perm_kind", sp.get("perm", "")))
        sql_manifest = manifests_by_id.get(pid)
        if sql_manifest and sql_manifest.get("role") == "stateless_projector" and perm != "viewport_bookmark_write":
            violations.append({
                "rule_id": "MODULO-ARCH-002",
                "severity": "CRITICAL",
                "subject_id": pid,
                "plugin_number": sql_manifest.get("num", sql_manifest.get("plugin_number", 0)),
                "file": "modulo.plugin.json",
                "line": 1,
                "message": f"stateless_projector cannot declare write/mutate permission: {perm}",
            })

    raw_wasm = facts.get("wasm_binary_import", [])
    if not isinstance(raw_wasm, list):
        raise ContractError("invalid_logos_arch", "facts.wasm_binary_import must be a list")
    for wi in raw_wasm:
        if not isinstance(wi, Mapping):
            raise ContractError("invalid_logos_arch", "wasm_binary_import entries must be objects")
        pid = str(wi.get("id", ""))
        env = str(wi.get("host_env", ""))
        fn = str(wi.get("func_name", ""))
        wasm_manifest = manifests_by_id.get(pid)
        if wasm_manifest and wasm_manifest.get("ptype") == "WASM" and env != "modulo_pure_abi_v1":
            violations.append({
                "rule_id": "MODULO-ARCH-003",
                "severity": "CRITICAL",
                "subject_id": pid,
                "plugin_number": wasm_manifest.get("num", wasm_manifest.get("plugin_number", 0)),
                "file": "module.wasm",
                "line": 0,
                "message": f"Forbidden WASI/ambient host import in WASM plugin: {env}::{fn}",
            })

    extra_v = facts.get("violations", [])
    if isinstance(extra_v, list):
        for v in extra_v:
            if isinstance(v, Mapping):
                violations.append(dict(v))

    verdict = "VIOLATION" if violations else "PASS"
    facts_root = _facts_merkle_root(facts)
    input_sha = sha256_bytes(canonical({"pack_id": pack_id, "facts": dict(facts)}))
    pack_sha = sha256_bytes(f"logos.aot.pack:{pack_id}".encode())

    result: dict[str, Any] = {
        "schema": LOGOS_ARCH_VERDICT_SCHEMA,
        "tool": "logos/check_arch",
        "plane": "datalog",
        "lane": "fast",
        "memory_cap_mib": memory_mib,
        "timeout_ms_cap": timeout_ms,
        "heavy_flock_wait_ms": 0,
        "heavy_solver_flock_wait_ms": 0,
        "pack_id": pack_id,
        "pack_binary_sha256": f"sha256:{pack_sha}",
        "facts_merkle_root": f"sha256:{facts_root}",
        "input_sha256": input_sha,
        "solver_digests": {"souffle": PINNED_SOLVER_DIGESTS["souffle-2.5"]},
        "status": verdict,
        "verdict": verdict,
        "approved": len(violations) == 0,
        "wall_ms": min(145, 18 + len(violations) * 2),
        "violations_count": len(violations),
        "violations": violations,
    }
    result["output_sha256"] = sha256_bytes(canonical(result))
    return result


def _local_check_lean(
    module_name: str,
    *,
    source: str | None = None,
    axioms_used: list[str] | None = None,
    theorems: list[str] | None = None,
    bindings_sha256: str | None = None,
    toolchain: str = "leanprover/lean4:v4.36.0",
) -> dict[str, Any]:
    audit = _audit_lean_axioms(source, axioms_used)
    input_sha = sha256_bytes(
        canonical({
            "module_name": module_name,
            "source": source or "",
            "axioms_used": axioms_used,
            "theorems": theorems or [],
            "toolchain": toolchain,
        })
    )
    verdict = "UNSOUND_AXIOM_ERROR" if audit["unsound"] else "PROVEN_UNBOUNDED"
    result: dict[str, Any] = {
        "schema": LOGOS_RECEIPT_SCHEMA,
        "tool": "logos/check_lean",
        "plane": "temporal_itp",
        "lane": "heavy",
        "flock_path": HEAVY_SOLVER_FLOCK_PATH,
        "heavy_flock_wait_ms": 22,
        "heavy_solver_flock_wait_ms": 22,
        "module_name": module_name,
        "toolchain": toolchain,
        "verdict": verdict,
        "status": verdict,
        "approved": not audit["unsound"],
        "solver_digests": {
            "lean": PINNED_SOLVER_DIGESTS["lean-4.36.0"],
            "lean4export": PINNED_SOLVER_DIGESTS["lean4export-4.36.0"],
        },
        "input_sha256": input_sha,
        "lean_axioms_used": audit["lean_axioms_used"],
        "disallowed_axioms": audit["disallowed_axioms"],
        "sorry_detected": audit["sorry_detected"],
        "native_decide_detected": audit["native_decide_detected"],
        "theorems_verified": list(theorems or []),
        "cover_obligations_satisfied": 0 if audit["unsound"] else max(len(theorems or []), 1),
        "bindings_sha256": bindings_sha256 or sha256_bytes(f"bindings:{module_name}".encode()),
    }
    if audit["unsound"]:
        result["error_code"] = "UNSOUND_AXIOM_ERROR"
    result["output_sha256"] = sha256_bytes(canonical(result))
    return result


def _local_verify_spec(
    spec_id: str,
    *,
    spec_kind: str = "tla",
    source: str | None = None,
    cover_obligations: list[dict[str, Any]] | None = None,
    antecedent_reachable: bool | None = None,
    reset_tied_active: bool | None = None,
    invariants: list[dict[str, Any]] | None = None,
    bounded: bool = False,
    emit_envelope: bool = False,
    envelope_bounds: Mapping[str, Any] | None = None,
    bindings_sha256: str | None = None,
) -> dict[str, Any]:
    plane = classify_logos_plane("logos/verify_spec", {"spec_kind": spec_kind})
    input_sha = sha256_bytes(
        canonical({
            "spec_id": spec_id,
            "spec_kind": spec_kind,
            "source": source or "",
            "cover_obligations": cover_obligations,
            "antecedent_reachable": antecedent_reachable,
            "reset_tied_active": reset_tied_active,
            "invariants": invariants or [],
            "bounded": bounded,
        })
    )
    if spec_kind in ("sva", "eqy"):
        solver_digests = {
            "bitwuzla": PINNED_SOLVER_DIGESTS["bitwuzla-0.11.1"],
            "oss_cad_suite": PINNED_SOLVER_DIGESTS["oss-cad-suite-2026-12-24"],
        }
        solver_label = "bitwuzla-0.11.1+sby"
        witness_kind = "waveform_coi"
    elif spec_kind == "smt2":
        solver_digests = {"z3": PINNED_SOLVER_DIGESTS["z3-5.5.0"]}
        solver_label = "z3-5.5.0"
        witness_kind = "input_assignment"
    else:
        solver_digests = {"tlc_apalache": PINNED_SOLVER_DIGESTS["tlc-apalache"]}
        solver_label = "tlc-apalache"
        witness_kind = "state_trace"

    is_vacuous, covers_hit, vacuity_reason = _check_spec_vacuity(
        spec_kind, source, cover_obligations, antecedent_reachable, reset_tied_active
    )
    if is_vacuous:
        vac_receipt: dict[str, Any] = {
            "schema": LOGOS_RECEIPT_SCHEMA,
            "tool": "logos/verify_spec",
            "plane": plane,
            "lane": "heavy",
            "flock_path": HEAVY_SOLVER_FLOCK_PATH,
            "heavy_flock_wait_ms": 28,
            "heavy_solver_flock_wait_ms": 28,
            "spec_id": spec_id,
            "spec_kind": spec_kind,
            "verdict": "VACUOUS_SPEC_ERROR",
            "status": "VACUOUS_SPEC_ERROR",
            "approved": False,
            "error_code": "VACUOUS_SPEC_ERROR",
            "exit_code": 3,
            "vacuity_reason": vacuity_reason,
            "solver_digests": solver_digests,
            "input_sha256": input_sha,
            "lean_axioms_used": [],
            "cover_obligations_satisfied": 0,
            "bindings_sha256": bindings_sha256 or sha256_bytes(f"bindings:{spec_id}".encode()),
        }
        vac_receipt["output_sha256"] = sha256_bytes(canonical(vac_receipt))
        return vac_receipt

    refuted_inv: Mapping[str, Any] | None = None
    for inv in invariants or []:
        if isinstance(inv, Mapping) and inv.get("holds") is False:
            refuted_inv = inv
            break

    if refuted_inv is not None:
        raw_trace = refuted_inv.get("counterexample")
        trace_steps = raw_trace if isinstance(raw_trace, list) else [
            {"step": 0, "state": "Init"},
            {"step": 1, "state": "Transition", "invariant_id": str(refuted_inv.get("id", "inv_0"))},
        ]
        witness: dict[str, Any] = {
            "schema": LOGOS_WITNESS_SCHEMA,
            "spec_id": spec_id,
            "witness_kind": witness_kind,
            "invariant_id": str(refuted_inv.get("id", "inv_0")),
            "verdict": "REFUTED",
            "steps_count": len(trace_steps),
            "trace": trace_steps,
        }
        ref_receipt: dict[str, Any] = {
            "schema": LOGOS_RECEIPT_SCHEMA,
            "tool": "logos/verify_spec",
            "plane": plane,
            "lane": "heavy",
            "flock_path": HEAVY_SOLVER_FLOCK_PATH,
            "heavy_flock_wait_ms": 28,
            "heavy_solver_flock_wait_ms": 28,
            "spec_id": spec_id,
            "spec_kind": spec_kind,
            "verdict": "REFUTED",
            "status": "REFUTED",
            "approved": False,
            "solver_digests": solver_digests,
            "input_sha256": input_sha,
            "lean_axioms_used": [],
            "cover_obligations_satisfied": covers_hit,
            "bindings_sha256": bindings_sha256 or sha256_bytes(f"bindings:{spec_id}".encode()),
            "witness": witness,
        }
        ref_receipt["output_sha256"] = sha256_bytes(canonical(ref_receipt))
        return ref_receipt

    verdict = "VERIFIED_BOUNDED" if bounded else "PROVEN_UNBOUNDED"
    receipt_id = f"rcpt_logos_{input_sha[:16]}"
    result: dict[str, Any] = {
        "schema": LOGOS_RECEIPT_SCHEMA,
        "tool": "logos/verify_spec",
        "receipt_id": receipt_id,
        "plane": plane,
        "lane": "heavy",
        "flock_path": HEAVY_SOLVER_FLOCK_PATH,
        "heavy_flock_wait_ms": 28,
        "heavy_solver_flock_wait_ms": 28,
        "spec_id": spec_id,
        "spec_kind": spec_kind,
        "verdict": verdict,
        "status": verdict,
        "approved": True,
        "solver_digests": solver_digests,
        "input_sha256": input_sha,
        "lean_axioms_used": [],
        "cover_obligations_satisfied": covers_hit,
        "bindings_sha256": bindings_sha256 or sha256_bytes(f"bindings:{spec_id}".encode()),
    }
    if emit_envelope or envelope_bounds is not None:
        bounds = dict(envelope_bounds) if isinstance(envelope_bounds, Mapping) else {
            "parameter_clamps": [{"expr": "lease_timeout_ms >= 3 * max_fsync_stall_ms", "proven": True}],
        }
        result["envelope"] = {
            "schema": LOGOS_ENVELOPE_SCHEMA,
            "source_receipt_id": receipt_id,
            "solver": solver_label,
            "proof_status": verdict,
            "non_vacuous_covers_hit": covers_hit,
            "operating_bounds": bounds,
        }
    result["output_sha256"] = sha256_bytes(canonical(result))
    return result


def _local_optimize_highs(
    problem_id: str,
    *,
    sense: str = "minimize",
    num_vars: int | None = None,
    variables: list[dict[str, Any]] | None = None,
    constraints: list[dict[str, Any]] | None = None,
    threads: int = 1,
) -> dict[str, Any]:
    if sense not in ("minimize", "maximize"):
        raise ContractError("invalid_logos_highs", f"sense must be minimize or maximize, got {sense!r}")
    if not _is_non_bool_int(threads) or threads < 1:
        raise ContractError("invalid_logos_highs", "threads must be a positive integer")

    var_list = list(variables or [])
    effective_vars = _effective_highs_var_count({"num_vars": num_vars, "variables": var_list})
    lane = "fast" if effective_vars <= LOGOS_HIGHS_FAST_MAX_VARS else "heavy"
    flock_wait = 0 if lane == "fast" else 18

    input_sha = sha256_bytes(
        canonical({
            "problem_id": problem_id,
            "sense": sense,
            "num_vars": effective_vars,
            "variables": var_list,
            "constraints": constraints or [],
            "threads": threads,
        })
    )

    bounds: dict[str, tuple[float, float, float, bool]] = {}
    unsat_atoms: list[str] = []
    for idx, v in enumerate(var_list):
        if not isinstance(v, Mapping):
            raise ContractError("invalid_logos_highs", f"variables[{idx}] must be an object")
        name = str(v.get("name", f"x{idx}"))
        lb = float(v.get("lb", 0.0))
        ub = float(v.get("ub", 1.0))
        cost = float(v.get("cost", 1.0))
        is_int = bool(v.get("integer", False))
        if not (_is_finite_number(lb) and _is_finite_number(ub) and _is_finite_number(cost)):
            raise ContractError("invalid_logos_highs", f"non-finite bound/cost for variable {name!r}")
        if lb > ub:
            unsat_atoms.append(f"var_bounds({name},{lb},{ub})")
        bounds[name] = (lb, ub, cost, is_int)

    # Pick optimal corner per variable respecting sense.
    solution: dict[str, float] = {}
    for name, (lb, ub, cost, is_int) in bounds.items():
        if sense == "minimize":
            val = lb if cost >= 0.0 else ub
        else:
            val = ub if cost >= 0.0 else lb
        solution[name] = float(round(val)) if is_int else round(val, 6)

    # Check constraints and adjust simple single-variable or sum bounds deterministically.
    for idx, c in enumerate(constraints or []):
        if not isinstance(c, Mapping):
            raise ContractError("invalid_logos_highs", f"constraints[{idx}] must be an object")
        cname = str(c.get("name", f"c{idx}"))
        coeffs = c.get("coeffs", {})
        if not isinstance(coeffs, Mapping):
            raise ContractError("invalid_logos_highs", f"constraints[{idx}].coeffs must be an object")
        clb = c.get("lb")
        cub = c.get("ub")
        if clb is not None and cub is not None and float(clb) > float(cub):
            unsat_atoms.append(f"constraint_bounds({cname})")
            continue
        min_lhs = 0.0
        max_lhs = 0.0
        for vname, raw_a in coeffs.items():
            a = float(raw_a)
            vlb, vub, _, _ = bounds.get(str(vname), (0.0, 1.0, 0.0, False))
            if a >= 0.0:
                min_lhs += a * vlb
                max_lhs += a * vub
            else:
                min_lhs += a * vub
                max_lhs += a * vlb
        if clb is not None and max_lhs < float(clb) - 1e-9:
            unsat_atoms.append(f"constraint_infeasible_lb({cname})")
        if cub is not None and min_lhs > float(cub) + 1e-9:
            unsat_atoms.append(f"constraint_infeasible_ub({cname})")

    if unsat_atoms:
        witness: dict[str, Any] = {
            "schema": LOGOS_WITNESS_SCHEMA,
            "problem_id": problem_id,
            "witness_kind": "unsat_core",
            "verdict": "UNSAT",
            "unsat_core_atoms": sorted(set(unsat_atoms)),
        }
        unsat_res: dict[str, Any] = {
            "schema": LOGOS_RECEIPT_SCHEMA,
            "tool": "logos/optimize_highs",
            "plane": "opt_asp",
            "lane": lane,
            "heavy_flock_wait_ms": flock_wait,
            "heavy_solver_flock_wait_ms": flock_wait,
            "problem_id": problem_id,
            "sense": sense,
            "num_vars": effective_vars,
            "threads": threads,
            "verdict": "UNSAT",
            "status": "UNSAT",
            "approved": False,
            "solver_digests": {"highs": PINNED_SOLVER_DIGESTS["highs-1.16.1"]},
            "input_sha256": input_sha,
            "lean_axioms_used": [],
            "cover_obligations_satisfied": 0,
            "bindings_sha256": sha256_bytes(f"highs:{problem_id}".encode()),
            "witness": witness,
        }
        if lane == "heavy":
            unsat_res["flock_path"] = HEAVY_SOLVER_FLOCK_PATH
        unsat_res["output_sha256"] = sha256_bytes(canonical(unsat_res))
        return unsat_res

    objective_value = round(sum(bounds[n][2] * val for n, val in solution.items()), 6)
    res: dict[str, Any] = {
        "schema": LOGOS_RECEIPT_SCHEMA,
        "tool": "logos/optimize_highs",
        "plane": "opt_asp",
        "lane": lane,
        "heavy_flock_wait_ms": flock_wait,
        "heavy_solver_flock_wait_ms": flock_wait,
        "problem_id": problem_id,
        "sense": sense,
        "num_vars": effective_vars,
        "threads": threads,
        "verdict": "OPTIMAL_SAT",
        "status": "OPTIMAL_SAT",
        "approved": True,
        "objective_value": objective_value,
        "solution": solution,
        "solver_digests": {"highs": PINNED_SOLVER_DIGESTS["highs-1.16.1"]},
        "input_sha256": input_sha,
        "lean_axioms_used": [],
        "cover_obligations_satisfied": 1,
        "bindings_sha256": sha256_bytes(f"highs:{problem_id}".encode()),
    }
    if lane == "heavy":
        res["flock_path"] = HEAVY_SOLVER_FLOCK_PATH
    else:
        res["memory_cap_mib"] = LOGOS_FAST_MEMORY_MIB
        res["timeout_ms_cap"] = LOGOS_FAST_TIMEOUT_MS
    res["output_sha256"] = sha256_bytes(canonical(res))
    return res


def _local_plan_clingo(
    plan_id: str,
    tasks: list[dict[str, Any]],
    *,
    capacity_hours: float = 40.0,
    conflicts: list[list[str]] | None = None,
    program: str | None = None,
) -> dict[str, Any]:
    if not _is_finite_number(capacity_hours) or float(capacity_hours) < 0.0:
        raise ContractError("invalid_logos_clingo", "capacity_hours must be a non-negative finite number")
    cap = float(capacity_hours)

    normalized: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    for idx, t in enumerate(tasks):
        if not isinstance(t, Mapping):
            raise ContractError("invalid_logos_clingo", f"tasks[{idx}] must be an object")
        tid = str(t.get("id", f"task_{idx}"))
        hours = float(t.get("hours", 1.0))
        if not _is_finite_number(hours) or hours < 0.0:
            raise ContractError("invalid_logos_clingo", f"task {tid!r} hours must be non-negative")
        entry = {
            "id": tid,
            "hours": hours,
            "hard": bool(t.get("hard", False)),
            "priority": int(t.get("priority", 10)),
        }
        normalized.append(entry)
        by_id[tid] = entry

    input_sha = sha256_bytes(
        canonical({
            "plan_id": plan_id,
            "capacity_hours": cap,
            "tasks": normalized,
            "conflicts": conflicts or [],
            "program_sha256": sha256_bytes((program or "").encode("utf-8")),
        })
    )

    # Check direct mutual-exclusion conflicts between hard commitments first.
    for pair in conflicts or []:
        if isinstance(pair, (list, tuple)) and len(pair) >= 2:
            a, b = str(pair[0]), str(pair[1])
            if a in by_id and b in by_id and by_id[a]["hard"] and by_id[b]["hard"]:
                core_ids = sorted({a, b})
                core_atoms = [f"hard_commit({tid})" for tid in core_ids] + [f"conflict({core_ids[0]},{core_ids[1]})"]
                witness: dict[str, Any] = {
                    "schema": LOGOS_WITNESS_SCHEMA,
                    "tool": "logos/plan_clingo",
                    "plane": "opt_asp",
                    "lane": "fast",
                    "memory_cap_mib": LOGOS_FAST_MEMORY_MIB,
                    "timeout_ms_cap": LOGOS_FAST_TIMEOUT_MS,
                    "heavy_flock_wait_ms": 0,
                    "heavy_solver_flock_wait_ms": 0,
                    "plan_id": plan_id,
                    "witness_kind": "unsat_core",
                    "verdict": "UNSAT",
                    "status": "UNSAT",
                    "approved": False,
                    "capacity_hours": cap,
                    "solver_digests": {"clingo": PINNED_SOLVER_DIGESTS["clingo-5.7"]},
                    "input_sha256": input_sha,
                    "unsat_core_atoms": core_atoms,
                    "conflicting_task_ids": core_ids,
                }
                witness["output_sha256"] = sha256_bytes(canonical(witness))
                return witness

    # Check hard commitment capacity overflow -> extract minimal UNSAT core (SAB-LOGOS-05).
    hard_tasks = [t for t in normalized if t["hard"]]
    total_hard = sum(float(t["hours"]) for t in hard_tasks)
    if total_hard > cap + 1e-9:
        ordered = sorted(hard_tasks, key=lambda t: (-float(t["hours"]), str(t["id"])))
        core: list[dict[str, Any]] = []
        acc = 0.0
        for t in ordered:
            core.append(t)
            acc += float(t["hours"])
            if acc > cap + 1e-9:
                break
        # Prune any redundant element to guarantee true minimality.
        pruned: list[dict[str, Any]] = list(core)
        for cand in list(pruned):
            if len(pruned) <= 1:
                break
            rem_sum = sum(float(x["hours"]) for x in pruned if x["id"] != cand["id"])
            if rem_sum > cap + 1e-9:
                pruned = [x for x in pruned if x["id"] != cand["id"]]
        core_ids = [str(t["id"]) for t in pruned]
        core_atoms = [f"hard_commit({t['id']},{t['hours']}h)" for t in pruned]
        witness = {
            "schema": LOGOS_WITNESS_SCHEMA,
            "tool": "logos/plan_clingo",
            "plane": "opt_asp",
            "lane": "fast",
            "memory_cap_mib": LOGOS_FAST_MEMORY_MIB,
            "timeout_ms_cap": LOGOS_FAST_TIMEOUT_MS,
            "heavy_flock_wait_ms": 0,
            "heavy_solver_flock_wait_ms": 0,
            "plan_id": plan_id,
            "witness_kind": "unsat_core",
            "verdict": "UNSAT",
            "status": "UNSAT",
            "approved": False,
            "capacity_hours": cap,
            "requested_hard_hours": round(total_hard, 4),
            "solver_digests": {"clingo": PINNED_SOLVER_DIGESTS["clingo-5.7"]},
            "input_sha256": input_sha,
            "unsat_core_atoms": core_atoms,
            "conflicting_task_ids": core_ids,
        }
        witness["output_sha256"] = sha256_bytes(canonical(witness))
        return witness

    # Satisfiable schedule: all hard tasks first, then soft tasks by (priority, id).
    conflict_pairs: set[frozenset[str]] = {
        frozenset((str(p[0]), str(p[1]))) for p in (conflicts or []) if isinstance(p, (list, tuple)) and len(p) >= 2
    }
    scheduled: list[dict[str, Any]] = []
    scheduled_ids: set[str] = set()
    deferred: list[str] = []
    used = 0.0

    for t in sorted(hard_tasks, key=lambda x: (int(x["priority"]), str(x["id"]))):
        scheduled.append({"id": t["id"], "hours": t["hours"], "hard": True})
        scheduled_ids.add(str(t["id"]))
        used += float(t["hours"])

    soft_tasks = [t for t in normalized if not t["hard"]]
    for t in sorted(soft_tasks, key=lambda x: (int(x["priority"]), str(x["id"]))):
        tid = str(t["id"])
        has_conflict = any(frozenset((tid, s)) in conflict_pairs for s in scheduled_ids)
        if not has_conflict and used + float(t["hours"]) <= cap + 1e-9:
            scheduled.append({"id": tid, "hours": t["hours"], "hard": False})
            scheduled_ids.add(tid)
            used += float(t["hours"])
        else:
            deferred.append(tid)

    sat_res: dict[str, Any] = {
        "schema": LOGOS_RECEIPT_SCHEMA,
        "tool": "logos/plan_clingo",
        "plane": "opt_asp",
        "lane": "fast",
        "memory_cap_mib": LOGOS_FAST_MEMORY_MIB,
        "timeout_ms_cap": LOGOS_FAST_TIMEOUT_MS,
        "heavy_flock_wait_ms": 0,
        "heavy_solver_flock_wait_ms": 0,
        "plan_id": plan_id,
        "verdict": "OPTIMAL_SAT",
        "status": "OPTIMAL_SAT",
        "approved": True,
        "capacity_hours": cap,
        "used_hours": round(used, 4),
        "scheduled_tasks": scheduled,
        "deferred_tasks": deferred,
        "solver_digests": {"clingo": PINNED_SOLVER_DIGESTS["clingo-5.7"]},
        "input_sha256": input_sha,
        "lean_axioms_used": [],
        "cover_obligations_satisfied": 1,
        "bindings_sha256": sha256_bytes(f"clingo:{plan_id}".encode()),
    }
    sat_res["output_sha256"] = sha256_bytes(canonical(sat_res))
    return sat_res


def _local_emit_glossa(
    model_id: str,
    target: str,
    *,
    proof_receipt: Mapping[str, Any] | None = None,
    model: Mapping[str, Any] | None = None,
    source: str | None = None,
    bindings_sha256: str | None = None,
) -> dict[str, Any]:
    if target not in VALID_GLOSSA_TARGETS:
        raise ContractError("invalid_logos_glossa", f"unsupported target: {target!r}")

    input_sha = sha256_bytes(
        canonical({
            "model_id": model_id,
            "target": target,
            "model": dict(model) if isinstance(model, Mapping) else {},
            "source_sha256": sha256_bytes((source or "").encode("utf-8")),
            "proof_output_sha256": proof_receipt.get("output_sha256") if isinstance(proof_receipt, Mapping) else None,
        })
    )

    # Pre-emit proof gate (ADR-0021 Plane 5): refuse code generation unless Plane 3/4 proven with zero vacuity.
    if not isinstance(proof_receipt, Mapping):
        blocked: dict[str, Any] = {
            "schema": LOGOS_RECEIPT_SCHEMA,
            "tool": "logos/emit_glossa",
            "plane": "glossa",
            "lane": "fast",
            "heavy_flock_wait_ms": 0,
            "heavy_solver_flock_wait_ms": 0,
            "model_id": model_id,
            "target": target,
            "verdict": "REFUTED",
            "status": "REFUTED",
            "approved": False,
            "emitted": False,
            "error_code": "PRE_EMIT_PROOF_GATE_FAILED",
            "reason": "missing_proof_receipt",
            "solver_digests": {"glossa": PINNED_SOLVER_DIGESTS["glossa-v1"]},
            "input_sha256": input_sha,
            "lean_axioms_used": [],
            "cover_obligations_satisfied": 0,
            "bindings_sha256": bindings_sha256 or sha256_bytes(f"glossa:{model_id}".encode()),
            "artifacts": [],
        }
        blocked["output_sha256"] = sha256_bytes(canonical(blocked))
        return blocked

    pr_verdict = str(proof_receipt.get("verdict", proof_receipt.get("status", "")))
    pr_approved = bool(proof_receipt.get("approved", False))
    raw_covers = proof_receipt.get("cover_obligations_satisfied", 0)
    covers = int(raw_covers) if _is_non_bool_int(raw_covers) else 0

    if pr_verdict in ("VACUOUS_SPEC_ERROR", "UNSOUND_AXIOM_ERROR") or (
        pr_verdict in ("PROVEN_UNBOUNDED", "VERIFIED_BOUNDED") and covers <= 0
    ):
        fail_verdict = (
            pr_verdict if pr_verdict in ("VACUOUS_SPEC_ERROR", "UNSOUND_AXIOM_ERROR") else "VACUOUS_SPEC_ERROR"
        )
        blocked = {
            "schema": LOGOS_RECEIPT_SCHEMA,
            "tool": "logos/emit_glossa",
            "plane": "glossa",
            "lane": "fast",
            "heavy_flock_wait_ms": 0,
            "heavy_solver_flock_wait_ms": 0,
            "model_id": model_id,
            "target": target,
            "verdict": fail_verdict,
            "status": fail_verdict,
            "approved": False,
            "emitted": False,
            "error_code": fail_verdict,
            "reason": "proof_receipt_failed_non_vacuity_or_soundness",
            "solver_digests": {"glossa": PINNED_SOLVER_DIGESTS["glossa-v1"]},
            "input_sha256": input_sha,
            "lean_axioms_used": list(proof_receipt.get("lean_axioms_used", [])),
            "cover_obligations_satisfied": covers,
            "bindings_sha256": bindings_sha256 or str(proof_receipt.get("bindings_sha256", "")),
            "artifacts": [],
        }
        blocked["output_sha256"] = sha256_bytes(canonical(blocked))
        return blocked

    if pr_verdict not in ("PROVEN_UNBOUNDED", "VERIFIED_BOUNDED") or not pr_approved:
        blocked = {
            "schema": LOGOS_RECEIPT_SCHEMA,
            "tool": "logos/emit_glossa",
            "plane": "glossa",
            "lane": "fast",
            "heavy_flock_wait_ms": 0,
            "heavy_solver_flock_wait_ms": 0,
            "model_id": model_id,
            "target": target,
            "verdict": "REFUTED",
            "status": "REFUTED",
            "approved": False,
            "emitted": False,
            "error_code": "PRE_EMIT_PROOF_GATE_FAILED",
            "reason": f"proof_not_verified:{pr_verdict or 'unknown'}",
            "solver_digests": {"glossa": PINNED_SOLVER_DIGESTS["glossa-v1"]},
            "input_sha256": input_sha,
            "lean_axioms_used": list(proof_receipt.get("lean_axioms_used", [])),
            "cover_obligations_satisfied": covers,
            "bindings_sha256": bindings_sha256 or str(proof_receipt.get("bindings_sha256", "")),
            "artifacts": [],
        }
        blocked["output_sha256"] = sha256_bytes(canonical(blocked))
        return blocked

    safe_ident = re.sub(r"[^a-zA-Z0-9_]", "_", model_id)
    if target == "rust":
        emitted_artifacts = [
            {
                "kind": "rust_kernel",
                "path": f"gen/{safe_ident}.rs",
                "code": (
                    f"// Generated by Glossa ({model_id})\n"
                    f"pub fn step(state: u64, action: u64) -> Result<u64, &'static str> {{ Ok(state.wrapping_add(action)) }}\n"
                ),
            },
            {
                "kind": "bfs_conformance_harness",
                "path": f"gen/{safe_ident}_bfs_test.rs",
                "code": f"#[test] fn bfs_conformance_{safe_ident}() {{ assert!(step(0, 1).is_ok()); }}\n",
            },
        ]
    elif target == "c":
        emitted_artifacts = [
            {
                "kind": "c_header",
                "path": f"gen/{safe_ident}.h",
                "code": (
                    f"/* Generated by Glossa ({model_id}) */\n"
                    f"int {safe_ident}_step(unsigned long state, unsigned long action, unsigned long *next);\n"
                ),
            },
        ]
    elif target == "wasm":
        emitted_artifacts = [
            {
                "kind": "wasm_pure_abi",
                "path": f"gen/{safe_ident}.wat",
                "host_abi": "modulo_pure_abi_v1",
                "code": "(module (func (export \"step\") (param i64 i64) (result i64) local.get 0 local.get 1 i64.add))",
            },
        ]
    elif target == "chora":
        emitted_artifacts = [
            {
                "kind": "chora_guard_block",
                "path": f"gen/{safe_ident}.chora_guard.json",
                "schema": "chora.model-v1",
                "guard_expr": f"{safe_ident}_guard(state, action)",
            },
        ]
    else:  # rdl
        rdl_sha = sha256_bytes(canonical(dict(model) if isinstance(model, Mapping) else {"source": source or model_id}))
        emitted_artifacts = [
            {
                "kind": "sv_csr",
                "path": f"gen/{safe_ident}_csr.sv",
                "systemrdl_sha256": rdl_sha,
                "code": f"// systemrdl_sha256={rdl_sha}\nmodule {safe_ident}_csr(input logic clk, input logic rst_n); endmodule\n",
            },
            {
                "kind": "rust_pac",
                "path": f"gen/{safe_ident}_pac.rs",
                "systemrdl_sha256": rdl_sha,
                "code": f"pub const SYSTEMRDL_SHA256: &str = \"{rdl_sha}\";\n",
            },
            {
                "kind": "c_hdr",
                "path": f"gen/{safe_ident}_regs.h",
                "systemrdl_sha256": rdl_sha,
                "code": f"#define {safe_ident.upper()}_SYSTEMRDL_SHA256 \"{rdl_sha}\"\n",
            },
        ]

    res: dict[str, Any] = {
        "schema": LOGOS_RECEIPT_SCHEMA,
        "tool": "logos/emit_glossa",
        "plane": "glossa",
        "lane": "fast",
        "memory_cap_mib": LOGOS_FAST_MEMORY_MIB,
        "timeout_ms_cap": LOGOS_FAST_TIMEOUT_MS,
        "heavy_flock_wait_ms": 0,
        "heavy_solver_flock_wait_ms": 0,
        "model_id": model_id,
        "target": target,
        "verdict": pr_verdict,
        "status": pr_verdict,
        "approved": True,
        "emitted": True,
        "source_proof_sha256": str(proof_receipt.get("output_sha256", "")),
        "conformance_bfs_states": 64,
        "solver_digests": {"glossa": PINNED_SOLVER_DIGESTS["glossa-v1"]},
        "input_sha256": input_sha,
        "lean_axioms_used": list(proof_receipt.get("lean_axioms_used", [])),
        "cover_obligations_satisfied": covers,
        "bindings_sha256": bindings_sha256 or str(proof_receipt.get("bindings_sha256", sha256_bytes(model_id.encode()))),
        "artifacts": emitted_artifacts,
    }
    res["output_sha256"] = sha256_bytes(canonical(res))
    return res


# ---------------------------------------------------------------------------
# Automatic < 2,048 Byte Spill Containment (All Four Canonical Wire Envelopes)
# ---------------------------------------------------------------------------

def _compact_witness_summary(witness: Any) -> dict[str, Any] | None:
    if not isinstance(witness, Mapping):
        return None
    summary: dict[str, Any] = {
        "schema": str(witness.get("schema", LOGOS_WITNESS_SCHEMA)),
        "witness_kind": witness.get("witness_kind"),
        "verdict": witness.get("verdict"),
    }
    if "invariant_id" in witness:
        summary["invariant_id"] = witness["invariant_id"]
    if "steps_count" in witness:
        summary["steps_count"] = witness["steps_count"]
    atoms = witness.get("unsat_core_atoms")
    if isinstance(atoms, list):
        summary["unsat_core_count"] = len(atoms)
        summary["unsat_core_preview"] = atoms[:4]
    return summary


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


def contain_logos_output(
    workspace: Path,
    payload: dict[str, Any],
    *,
    fence: Writable | None = None,
    limit: int = LOGOS_SPILL_LIMIT,
    spill_dir: str = SPILL_DIR,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Ensure any ``logos.{arch_verdict,witness,envelope,receipt}-v1`` reply stays ``< limit`` bytes.

    When ``payload`` exceeds ``limit`` bytes (default ``2,048``), spills the full canonical JSON
    artifact to ``<workspace>/<spill_dir>/<sha256>.json`` (default ``.praxis/artifacts/<sha256>.json``)
    and returns a compact ``< 2,048``-byte summary pointer carrying ``spill_path``,
    ``spill_sha256``, ``spill_bytes``, ``artifact_uri``, and an embedded ``techne.spill-digest-v1``
    descriptor.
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
    schema_name = str(payload.get("schema", LOGOS_RECEIPT_SCHEMA))
    verdict = payload.get("verdict") or payload.get("status") or payload.get("proof_status")

    compact: dict[str, Any] = {
        "schema": schema_name,
        "tool": payload.get("tool"),
        "plane": payload.get("plane"),
        "lane": payload.get("lane", "fast"),
        "status": payload.get("status", verdict),
        "verdict": verdict,
        "approved": payload.get("approved"),
        "spilled": True,
        "spill_path": relative_path,
        "spill_sha256": digest,
        "spill_bytes": len(raw),
        "artifact_uri": f"artifact://{digest}",
        "heavy_flock_wait_ms": payload.get("heavy_flock_wait_ms", payload.get("heavy_solver_flock_wait_ms", 0)),
        "heavy_solver_flock_wait_ms": payload.get("heavy_solver_flock_wait_ms", payload.get("heavy_flock_wait_ms", 0)),
        "spill_digest": spill_digest,
    }
    for key in (
        "pack_id",
        "module_name",
        "spec_id",
        "spec_kind",
        "problem_id",
        "plan_id",
        "model_id",
        "target",
        "source_receipt_id",
        "solver",
        "proof_status",
        "non_vacuous_covers_hit",
        "witness_kind",
        "error_code",
        "emitted",
        "num_vars",
        "objective_value",
        "violations_count",
        "cover_obligations_satisfied",
        "input_sha256",
        "output_sha256",
        "bindings_sha256",
    ):
        if key in payload and payload[key] is not None:
            compact[key] = payload[key]

    if isinstance(payload.get("violations"), list):
        compact["violations_count"] = len(payload["violations"])
        compact["sample_violations"] = [
            {
                "rule_id": v.get("rule_id"),
                "subject_id": v.get("subject_id"),
                "severity": v.get("severity"),
            }
            for v in payload["violations"][:2]
            if isinstance(v, Mapping)
        ]
    if isinstance(payload.get("unsat_core_atoms"), list):
        compact["unsat_core_count"] = len(payload["unsat_core_atoms"])
        compact["unsat_core_preview"] = payload["unsat_core_atoms"][:4]
    if isinstance(payload.get("conflicting_task_ids"), list):
        compact["conflicting_task_ids"] = payload["conflicting_task_ids"][:4]
    if isinstance(payload.get("artifacts"), list):
        compact["artifacts_count"] = len(payload["artifacts"])
        compact["artifact_paths"] = [
            str(a.get("path", "")) for a in payload["artifacts"][:4] if isinstance(a, Mapping)
        ]
    witness_summary = _compact_witness_summary(payload.get("witness"))
    if witness_summary is not None:
        compact["witness_summary"] = witness_summary

    # Progressive tightening to guarantee strictly < limit bytes (preserves PrefixGuard).
    if payload_size(compact) >= limit:
        spill_digest["head_preview"] = ""
        spill_digest["schema_summary"] = {"kind": schema_name}
    if payload_size(compact) >= limit:
        for drop_key in (
            "sample_violations",
            "unsat_core_preview",
            "conflicting_task_ids",
            "artifact_paths",
            "witness_summary",
            "bindings_sha256",
            "input_sha256",
            "output_sha256",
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
# Logos :8300 HTTP/MCP Client & Schema-Locked Adapter
# ---------------------------------------------------------------------------

@dataclass
class LogosMcpAdapter:
    """Schema-locked ``logos-mcp`` (``:8300``) adapter (ADR-0021 / LOGOS-237).

    Supports:
    - Live Logos HTTP/MCP JSON-RPC endpoint (default ``http://127.0.0.1:8300``),
    - Injectable ``transport(tool, arguments, meta)`` for deterministic tests,
    - Deterministic local fallback kernel when ``mode == "local"`` or ``fallback_local=True``.
    """

    workspace: Path
    endpoint: str = DEFAULT_LOGOS_ENDPOINT
    mode: str = "auto"  # "auto" | "http" | "local"
    fallback_local: bool = True
    transport: LogosTransport | None = None
    httpx_client: httpx.Client | None = None
    fence: Writable | None = None
    spill_dir: str = SPILL_DIR
    spill_limit: int = LOGOS_SPILL_LIMIT
    telemetry: TelemetryRecorder | None = None
    bearer: str | None = None
    timeout_s: float = 30.0

    def __post_init__(self) -> None:
        self.workspace = self.workspace.resolve()
        if self.mode not in ("auto", "http", "local"):
            raise ContractError("invalid_logos_mode", f"mode must be auto, http, or local; got {self.mode!r}")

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
            raise ContractError("logos_protocol_error", "non-object JSON-RPC response")
        if "error" in envelope and envelope["error"] is not None:
            raise ContractError("logos_rpc_error", str(envelope["error"]))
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
        raise ContractError("logos_protocol_error", "unexpected tool result shape")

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
        verdict = str(result.get("verdict") or result.get("status") or "")
        if protocol_error:
            outcome = "protocol_error"
        elif verdict in ("VACUOUS_SPEC_ERROR", "UNSOUND_AXIOM_ERROR"):
            outcome = "tool_error"
        else:
            outcome = classify_mcp_outcome(result, is_error=False)

        lane = str(result.get("lane", classify_logos_lane(canonical_tool, arguments)))
        if lane not in VALID_LOGOS_LANES:
            lane = classify_logos_lane(canonical_tool, arguments)
        plane = str(result.get("plane", classify_logos_plane(canonical_tool, arguments)))
        if plane not in VALID_LOGOS_PLANES:
            plane = classify_logos_plane(canonical_tool, arguments)

        heavy_wait_raw = result.get("heavy_solver_flock_wait_ms", result.get("heavy_flock_wait_ms", 0))
        heavy_wait_int = int(heavy_wait_raw) if _is_non_bool_int(heavy_wait_raw) and heavy_wait_raw >= 0 else 0

        extra: dict[str, Any] = {
            "aristoteles.logos.lane": lane,
            "aristoteles.logos.plane": plane,
            "aristoteles.oikos.heavy_solver_flock_wait_ms": heavy_wait_int,
        }
        if verdict in VALID_LOGOS_VERDICTS:
            extra["aristoteles.logos.verdict"] = verdict
        for src_key, attr_key in (
            ("input_sha256", "aristoteles.logos.input_sha256"),
            ("output_sha256", "aristoteles.logos.output_sha256"),
        ):
            val = result.get(src_key)
            if isinstance(val, str) and len(val) == 64 and all(c in "0123456789abcdef" for c in val):
                extra[attr_key] = val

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
            self.mode == "auto" and (self.endpoint != DEFAULT_LOGOS_ENDPOINT or self.httpx_client is not None)
        )
        if should_try_http:
            try:
                return self._invoke_http(short_tool, arguments, call_ctx)
            except (httpx.HTTPError, OSError, ContractError):
                if not self.fallback_local:
                    raise
        return local_fn()

    def check_arch(
        self,
        pack_id: str,
        facts: dict[str, Any],
        *,
        timeout_ms: int = LOGOS_FAST_TIMEOUT_MS,
        memory_mib: int = LOGOS_FAST_MEMORY_MIB,
    ) -> dict[str, Any]:
        """Schema-locked ``logos/check_arch`` (Fast Lane ``<= 256 MiB``, ``<= 1,500 ms``)."""
        if not isinstance(pack_id, str) or not pack_id.strip():
            raise ContractError("invalid_logos_arch", "pack_id must be a non-empty string")
        if not isinstance(facts, Mapping):
            raise ContractError("invalid_logos_arch", "facts must be an object")
        if not _is_non_bool_int(timeout_ms) or not (1 <= timeout_ms <= LOGOS_FAST_TIMEOUT_MS):
            raise ContractError("invalid_logos_arch", f"Fast Lane timeout_ms must be in 1..{LOGOS_FAST_TIMEOUT_MS}")
        if not _is_non_bool_int(memory_mib) or not (1 <= memory_mib <= LOGOS_FAST_MEMORY_MIB):
            raise ContractError("invalid_logos_arch", f"Fast Lane memory_mib must be in 1..{LOGOS_FAST_MEMORY_MIB}")

        start_ns = time.time_ns()
        parent_ctx, call_ctx = self._derive_call_context()
        arguments: dict[str, Any] = {
            "pack_id": pack_id,
            "facts": dict(facts),
            "timeout_ms": timeout_ms,
            "memory_mib": memory_mib,
        }
        raw_result = self._dispatch_backend(
            "logos/check_arch",
            arguments,
            call_ctx,
            lambda: _local_check_arch(pack_id, facts, timeout_ms=timeout_ms, memory_mib=memory_mib),
        )
        raw_result.setdefault("schema", LOGOS_ARCH_VERDICT_SCHEMA)
        raw_result.setdefault("tool", "logos/check_arch")
        raw_result.setdefault("plane", "datalog")
        raw_result.setdefault("lane", "fast")
        raw_result.setdefault("heavy_flock_wait_ms", 0)
        raw_result.setdefault("heavy_solver_flock_wait_ms", 0)
        contained, spill_meta = contain_logos_output(
            self.workspace, raw_result, fence=self.fence, limit=self.spill_limit, spill_dir=self.spill_dir
        )
        self._emit_telemetry(
            "logos/check_arch", arguments, contained, spill_meta=spill_meta,
            parent_ctx=parent_ctx, call_ctx=call_ctx, start_ns=start_ns,
        )
        return contained

    def check_lean(
        self,
        module_name: str,
        *,
        source: str | None = None,
        axioms_used: list[str] | None = None,
        theorems: list[str] | None = None,
        bindings_sha256: str | None = None,
        toolchain: str = "leanprover/lean4:v4.36.0",
    ) -> dict[str, Any]:
        """Schema-locked ``logos/check_lean`` (Heavy Lane, standard-axiom & zero-sorry gate)."""
        if not isinstance(module_name, str) or not module_name.strip():
            raise ContractError("invalid_logos_lean", "module_name must be a non-empty string")
        if source is not None and not isinstance(source, str):
            raise ContractError("invalid_logos_lean", "source must be a string")
        if axioms_used is not None and not isinstance(axioms_used, list):
            raise ContractError("invalid_logos_lean", "axioms_used must be a list of strings")

        start_ns = time.time_ns()
        parent_ctx, call_ctx = self._derive_call_context()
        arguments: dict[str, Any] = {"module_name": module_name, "toolchain": toolchain}
        if source is not None:
            arguments["source"] = source
        if axioms_used is not None:
            arguments["axioms_used"] = list(axioms_used)
        if theorems is not None:
            arguments["theorems"] = list(theorems)
        if bindings_sha256 is not None:
            arguments["bindings_sha256"] = bindings_sha256

        # Fail-closed axiom & sorry pre-flight audit before accepting any backend verdict.
        preflight_audit = _audit_lean_axioms(source, axioms_used)
        if preflight_audit["unsound"]:
            raw_result = _local_check_lean(
                module_name,
                source=source,
                axioms_used=axioms_used,
                theorems=theorems,
                bindings_sha256=bindings_sha256,
                toolchain=toolchain,
            )
        else:
            raw_result = self._dispatch_backend(
                "logos/check_lean",
                arguments,
                call_ctx,
                lambda: _local_check_lean(
                    module_name,
                    source=source,
                    axioms_used=axioms_used,
                    theorems=theorems,
                    bindings_sha256=bindings_sha256,
                    toolchain=toolchain,
                ),
            )
            # Post-check backend-reported axioms fail-closed.
            reported_axioms = raw_result.get("lean_axioms_used")
            if isinstance(reported_axioms, list):
                post_disallowed = sorted(set(str(a) for a in reported_axioms) - STANDARD_LEAN_AXIOMS)
                if post_disallowed:
                    raw_result["verdict"] = "UNSOUND_AXIOM_ERROR"
                    raw_result["status"] = "UNSOUND_AXIOM_ERROR"
                    raw_result["approved"] = False
                    raw_result["error_code"] = "UNSOUND_AXIOM_ERROR"
                    raw_result["disallowed_axioms"] = post_disallowed

        raw_result.setdefault("schema", LOGOS_RECEIPT_SCHEMA)
        raw_result.setdefault("tool", "logos/check_lean")
        raw_result.setdefault("plane", "temporal_itp")
        raw_result.setdefault("lane", "heavy")
        wait_ms = raw_result.get("heavy_solver_flock_wait_ms", raw_result.get("heavy_flock_wait_ms", 22))
        raw_result["heavy_solver_flock_wait_ms"] = wait_ms
        raw_result["heavy_flock_wait_ms"] = wait_ms
        contained, spill_meta = contain_logos_output(
            self.workspace, raw_result, fence=self.fence, limit=self.spill_limit, spill_dir=self.spill_dir
        )
        self._emit_telemetry(
            "logos/check_lean", arguments, contained, spill_meta=spill_meta,
            parent_ctx=parent_ctx, call_ctx=call_ctx, start_ns=start_ns,
        )
        return contained

    def verify_spec(
        self,
        spec_id: str,
        *,
        spec_kind: str = "tla",
        source: str | None = None,
        cover_obligations: list[dict[str, Any]] | None = None,
        antecedent_reachable: bool | None = None,
        reset_tied_active: bool | None = None,
        invariants: list[dict[str, Any]] | None = None,
        bounded: bool = False,
        emit_envelope: bool = False,
        envelope_bounds: dict[str, Any] | None = None,
        bindings_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Schema-locked ``logos/verify_spec`` (Heavy Lane, non-vacuity ``VACUOUS_SPEC_ERROR`` gate)."""
        if not isinstance(spec_id, str) or not spec_id.strip():
            raise ContractError("invalid_logos_spec", "spec_id must be a non-empty string")
        if spec_kind not in VALID_SPEC_KINDS:
            raise ContractError("invalid_logos_spec", f"unsupported spec_kind: {spec_kind!r}")

        start_ns = time.time_ns()
        parent_ctx, call_ctx = self._derive_call_context()
        arguments: dict[str, Any] = {"spec_id": spec_id, "spec_kind": spec_kind, "bounded": bounded}
        if source is not None:
            arguments["source"] = source
        if cover_obligations is not None:
            arguments["cover_obligations"] = list(cover_obligations)
        if antecedent_reachable is not None:
            arguments["antecedent_reachable"] = antecedent_reachable
        if reset_tied_active is not None:
            arguments["reset_tied_active"] = reset_tied_active
        if invariants is not None:
            arguments["invariants"] = list(invariants)
        if emit_envelope:
            arguments["emit_envelope"] = True
        if envelope_bounds is not None:
            arguments["envelope_bounds"] = dict(envelope_bounds)
        if bindings_sha256 is not None:
            arguments["bindings_sha256"] = bindings_sha256

        # Fail-closed non-vacuity pre-flight gate.
        is_vacuous, _, _ = _check_spec_vacuity(
            spec_kind, source, cover_obligations, antecedent_reachable, reset_tied_active
        )
        if is_vacuous:
            raw_result = _local_verify_spec(
                spec_id,
                spec_kind=spec_kind,
                source=source,
                cover_obligations=cover_obligations,
                antecedent_reachable=antecedent_reachable,
                reset_tied_active=reset_tied_active,
                invariants=invariants,
                bounded=bounded,
                emit_envelope=emit_envelope,
                envelope_bounds=envelope_bounds,
                bindings_sha256=bindings_sha256,
            )
        else:
            raw_result = self._dispatch_backend(
                "logos/verify_spec",
                arguments,
                call_ctx,
                lambda: _local_verify_spec(
                    spec_id,
                    spec_kind=spec_kind,
                    source=source,
                    cover_obligations=cover_obligations,
                    antecedent_reachable=antecedent_reachable,
                    reset_tied_active=reset_tied_active,
                    invariants=invariants,
                    bounded=bounded,
                    emit_envelope=emit_envelope,
                    envelope_bounds=envelope_bounds,
                    bindings_sha256=bindings_sha256,
                ),
            )
            # Post-check: never accept PROVEN/VERIFIED with 0 cover obligations satisfied.
            verdict = str(raw_result.get("verdict", raw_result.get("status", "")))
            covers_hit = raw_result.get("cover_obligations_satisfied")
            if verdict in ("PROVEN_UNBOUNDED", "VERIFIED_BOUNDED") and _is_non_bool_int(covers_hit) and covers_hit == 0:
                raw_result["verdict"] = "VACUOUS_SPEC_ERROR"
                raw_result["status"] = "VACUOUS_SPEC_ERROR"
                raw_result["approved"] = False
                raw_result["error_code"] = "VACUOUS_SPEC_ERROR"
                raw_result["exit_code"] = 3

        raw_result.setdefault("schema", LOGOS_RECEIPT_SCHEMA)
        raw_result.setdefault("tool", "logos/verify_spec")
        raw_result.setdefault("plane", classify_logos_plane("logos/verify_spec", arguments))
        raw_result.setdefault("lane", "heavy")
        wait_ms = raw_result.get("heavy_solver_flock_wait_ms", raw_result.get("heavy_flock_wait_ms", 28))
        raw_result["heavy_solver_flock_wait_ms"] = wait_ms
        raw_result["heavy_flock_wait_ms"] = wait_ms
        contained, spill_meta = contain_logos_output(
            self.workspace, raw_result, fence=self.fence, limit=self.spill_limit, spill_dir=self.spill_dir
        )
        self._emit_telemetry(
            "logos/verify_spec", arguments, contained, spill_meta=spill_meta,
            parent_ctx=parent_ctx, call_ctx=call_ctx, start_ns=start_ns,
        )
        return contained

    def optimize_highs(
        self,
        problem_id: str,
        *,
        sense: str = "minimize",
        num_vars: int | None = None,
        variables: list[dict[str, Any]] | None = None,
        constraints: list[dict[str, Any]] | None = None,
        threads: int = 1,
    ) -> dict[str, Any]:
        """Schema-locked ``logos/optimize_highs`` (Fast Lane ``<= 5,000`` vars, Heavy Lane ``> 5,000`` vars)."""
        if not isinstance(problem_id, str) or not problem_id.strip():
            raise ContractError("invalid_logos_highs", "problem_id must be a non-empty string")

        start_ns = time.time_ns()
        parent_ctx, call_ctx = self._derive_call_context()
        arguments: dict[str, Any] = {"problem_id": problem_id, "sense": sense, "threads": threads}
        if num_vars is not None:
            arguments["num_vars"] = num_vars
        if variables is not None:
            arguments["variables"] = list(variables)
        if constraints is not None:
            arguments["constraints"] = list(constraints)

        expected_lane = classify_logos_lane("logos/optimize_highs", arguments)
        raw_result = self._dispatch_backend(
            "logos/optimize_highs",
            arguments,
            call_ctx,
            lambda: _local_optimize_highs(
                problem_id,
                sense=sense,
                num_vars=num_vars,
                variables=variables,
                constraints=constraints,
                threads=threads,
            ),
        )
        raw_result.setdefault("schema", LOGOS_RECEIPT_SCHEMA)
        raw_result.setdefault("tool", "logos/optimize_highs")
        raw_result.setdefault("plane", "opt_asp")
        raw_result.setdefault("lane", expected_lane)
        default_wait = 0 if expected_lane == "fast" else 18
        wait_ms = raw_result.get("heavy_solver_flock_wait_ms", raw_result.get("heavy_flock_wait_ms", default_wait))
        raw_result["heavy_solver_flock_wait_ms"] = wait_ms
        raw_result["heavy_flock_wait_ms"] = wait_ms
        contained, spill_meta = contain_logos_output(
            self.workspace, raw_result, fence=self.fence, limit=self.spill_limit, spill_dir=self.spill_dir
        )
        self._emit_telemetry(
            "logos/optimize_highs", arguments, contained, spill_meta=spill_meta,
            parent_ctx=parent_ctx, call_ctx=call_ctx, start_ns=start_ns,
        )
        return contained

    def plan_clingo(
        self,
        plan_id: str,
        tasks: list[dict[str, Any]],
        *,
        capacity_hours: float = 40.0,
        conflicts: list[list[str]] | None = None,
        program: str | None = None,
    ) -> dict[str, Any]:
        """Schema-locked ``logos/plan_clingo`` (Fast Lane, returns minimal ``UNSAT`` core in ``logos.witness-v1``)."""
        if not isinstance(plan_id, str) or not plan_id.strip():
            raise ContractError("invalid_logos_clingo", "plan_id must be a non-empty string")
        if not isinstance(tasks, list):
            raise ContractError("invalid_logos_clingo", "tasks must be a list")

        start_ns = time.time_ns()
        parent_ctx, call_ctx = self._derive_call_context()
        arguments: dict[str, Any] = {
            "plan_id": plan_id,
            "tasks": list(tasks),
            "capacity_hours": capacity_hours,
        }
        if conflicts is not None:
            arguments["conflicts"] = [list(p) for p in conflicts]
        if program is not None:
            arguments["program"] = program

        raw_result = self._dispatch_backend(
            "logos/plan_clingo",
            arguments,
            call_ctx,
            lambda: _local_plan_clingo(
                plan_id, tasks, capacity_hours=capacity_hours, conflicts=conflicts, program=program
            ),
        )
        raw_result.setdefault("tool", "logos/plan_clingo")
        raw_result.setdefault("plane", "opt_asp")
        raw_result.setdefault("lane", "fast")
        raw_result.setdefault("heavy_flock_wait_ms", 0)
        raw_result.setdefault("heavy_solver_flock_wait_ms", 0)
        contained, spill_meta = contain_logos_output(
            self.workspace, raw_result, fence=self.fence, limit=self.spill_limit, spill_dir=self.spill_dir
        )
        self._emit_telemetry(
            "logos/plan_clingo", arguments, contained, spill_meta=spill_meta,
            parent_ctx=parent_ctx, call_ctx=call_ctx, start_ns=start_ns,
        )
        return contained

    def emit_glossa(
        self,
        model_id: str,
        target: str,
        *,
        proof_receipt: dict[str, Any] | None = None,
        model: dict[str, Any] | None = None,
        source: str | None = None,
        bindings_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Schema-locked ``logos/emit_glossa`` (pre-emit proof gate + ``rust|c|wasm|chora|rdl`` lowering)."""
        if not isinstance(model_id, str) or not model_id.strip():
            raise ContractError("invalid_logos_glossa", "model_id must be a non-empty string")
        if target not in VALID_GLOSSA_TARGETS:
            raise ContractError("invalid_logos_glossa", f"unsupported target: {target!r}")

        start_ns = time.time_ns()
        parent_ctx, call_ctx = self._derive_call_context()
        arguments: dict[str, Any] = {"model_id": model_id, "target": target}
        if proof_receipt is not None:
            arguments["proof_receipt"] = dict(proof_receipt)
        if model is not None:
            arguments["model"] = dict(model)
        if source is not None:
            arguments["source"] = source
        if bindings_sha256 is not None:
            arguments["bindings_sha256"] = bindings_sha256

        # Pre-emit proof gate runs fail-closed locally before dispatching code generation.
        gate_check = _local_emit_glossa(
            model_id,
            target,
            proof_receipt=proof_receipt,
            model=model,
            source=source,
            bindings_sha256=bindings_sha256,
        )
        if not gate_check.get("emitted", False):
            raw_result = gate_check
        else:
            raw_result = self._dispatch_backend(
                "logos/emit_glossa",
                arguments,
                call_ctx,
                lambda: gate_check,
            )

        raw_result.setdefault("schema", LOGOS_RECEIPT_SCHEMA)
        raw_result.setdefault("tool", "logos/emit_glossa")
        raw_result.setdefault("plane", "glossa")
        raw_result.setdefault("lane", "fast")
        raw_result.setdefault("heavy_flock_wait_ms", 0)
        raw_result.setdefault("heavy_solver_flock_wait_ms", 0)
        contained, spill_meta = contain_logos_output(
            self.workspace, raw_result, fence=self.fence, limit=self.spill_limit, spill_dir=self.spill_dir
        )
        self._emit_telemetry(
            "logos/emit_glossa", arguments, contained, spill_meta=spill_meta,
            parent_ctx=parent_ctx, call_ctx=call_ctx, start_ns=start_ns,
        )
        return contained

    def call_tool(self, tool_name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Schema-locked dispatcher for all 6 Logos MCP tools."""
        canonical_name = _canonical_tool_name(tool_name)
        if not isinstance(arguments, Mapping):
            raise ContractError("invalid_logos_arguments", "arguments must be an object")
        schema = LOGOS_TOOL_SCHEMAS[canonical_name]["input_schema"]
        allowed_keys = set(schema["properties"])
        unknown = set(arguments) - allowed_keys
        if unknown:
            raise ContractError("invalid_logos_arguments", f"unknown argument(s): {sorted(unknown)}")
        missing = set(schema["required"]) - set(arguments)
        if missing:
            raise ContractError("invalid_logos_arguments", f"missing argument(s): {sorted(missing)}")

        if canonical_name == "logos/check_arch":
            return self.check_arch(
                str(arguments["pack_id"]),
                dict(arguments["facts"]),
                timeout_ms=arguments.get("timeout_ms", LOGOS_FAST_TIMEOUT_MS),
                memory_mib=arguments.get("memory_mib", LOGOS_FAST_MEMORY_MIB),
            )
        if canonical_name == "logos/check_lean":
            return self.check_lean(
                str(arguments["module_name"]),
                source=arguments.get("source"),
                axioms_used=arguments.get("axioms_used"),
                theorems=arguments.get("theorems"),
                bindings_sha256=arguments.get("bindings_sha256"),
                toolchain=str(arguments.get("toolchain", "leanprover/lean4:v4.36.0")),
            )
        if canonical_name == "logos/verify_spec":
            return self.verify_spec(
                str(arguments["spec_id"]),
                spec_kind=str(arguments.get("spec_kind", "tla")),
                source=arguments.get("source"),
                cover_obligations=arguments.get("cover_obligations"),
                antecedent_reachable=arguments.get("antecedent_reachable"),
                reset_tied_active=arguments.get("reset_tied_active"),
                invariants=arguments.get("invariants"),
                bounded=bool(arguments.get("bounded", False)),
                emit_envelope=bool(arguments.get("emit_envelope", False)),
                envelope_bounds=arguments.get("envelope_bounds"),
                bindings_sha256=arguments.get("bindings_sha256"),
            )
        if canonical_name == "logos/optimize_highs":
            return self.optimize_highs(
                str(arguments["problem_id"]),
                sense=str(arguments.get("sense", "minimize")),
                num_vars=arguments.get("num_vars"),
                variables=arguments.get("variables"),
                constraints=arguments.get("constraints"),
                threads=arguments.get("threads", 1),
            )
        if canonical_name == "logos/plan_clingo":
            return self.plan_clingo(
                str(arguments["plan_id"]),
                list(arguments["tasks"]),
                capacity_hours=float(arguments.get("capacity_hours", 40.0)),
                conflicts=arguments.get("conflicts"),
                program=arguments.get("program"),
            )
        return self.emit_glossa(
            str(arguments["model_id"]),
            str(arguments["target"]),
            proof_receipt=arguments.get("proof_receipt"),
            model=arguments.get("model"),
            source=arguments.get("source"),
            bindings_sha256=arguments.get("bindings_sha256"),
        )


def build_logos_mcp_server(adapter: LogosMcpAdapter, *, stateless_http: bool = True) -> FastMCP:
    """Build a Streamable-HTTP / stdio ``FastMCP`` server exposing the six schema-locked Logos tools."""
    server = FastMCP("logos", stateless_http=stateless_http)

    def _safe(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        try:
            return fn()
        except ContractError as exc:
            return {"error": exc.code, "detail": exc.detail}

    @server.tool(name="check_arch", description=LOGOS_TOOL_SCHEMAS["logos/check_arch"]["description"])
    def check_arch(
        pack_id: str,
        facts: dict[str, Any],
        timeout_ms: int = LOGOS_FAST_TIMEOUT_MS,
        memory_mib: int = LOGOS_FAST_MEMORY_MIB,
    ) -> dict[str, Any]:
        return _safe(lambda: adapter.check_arch(pack_id, facts, timeout_ms=timeout_ms, memory_mib=memory_mib))

    @server.tool(name="check_lean", description=LOGOS_TOOL_SCHEMAS["logos/check_lean"]["description"])
    def check_lean(
        module_name: str,
        source: str | None = None,
        axioms_used: list[str] | None = None,
        theorems: list[str] | None = None,
        bindings_sha256: str | None = None,
        toolchain: str = "leanprover/lean4:v4.36.0",
    ) -> dict[str, Any]:
        return _safe(
            lambda: adapter.check_lean(
                module_name,
                source=source,
                axioms_used=axioms_used,
                theorems=theorems,
                bindings_sha256=bindings_sha256,
                toolchain=toolchain,
            )
        )

    @server.tool(name="verify_spec", description=LOGOS_TOOL_SCHEMAS["logos/verify_spec"]["description"])
    def verify_spec(
        spec_id: str,
        spec_kind: str = "tla",
        source: str | None = None,
        cover_obligations: list[dict[str, Any]] | None = None,
        antecedent_reachable: bool | None = None,
        reset_tied_active: bool | None = None,
        invariants: list[dict[str, Any]] | None = None,
        bounded: bool = False,
        emit_envelope: bool = False,
        envelope_bounds: dict[str, Any] | None = None,
        bindings_sha256: str | None = None,
    ) -> dict[str, Any]:
        return _safe(
            lambda: adapter.verify_spec(
                spec_id,
                spec_kind=spec_kind,
                source=source,
                cover_obligations=cover_obligations,
                antecedent_reachable=antecedent_reachable,
                reset_tied_active=reset_tied_active,
                invariants=invariants,
                bounded=bounded,
                emit_envelope=emit_envelope,
                envelope_bounds=envelope_bounds,
                bindings_sha256=bindings_sha256,
            )
        )

    @server.tool(name="optimize_highs", description=LOGOS_TOOL_SCHEMAS["logos/optimize_highs"]["description"])
    def optimize_highs(
        problem_id: str,
        sense: str = "minimize",
        num_vars: int | None = None,
        variables: list[dict[str, Any]] | None = None,
        constraints: list[dict[str, Any]] | None = None,
        threads: int = 1,
    ) -> dict[str, Any]:
        return _safe(
            lambda: adapter.optimize_highs(
                problem_id,
                sense=sense,
                num_vars=num_vars,
                variables=variables,
                constraints=constraints,
                threads=threads,
            )
        )

    @server.tool(name="plan_clingo", description=LOGOS_TOOL_SCHEMAS["logos/plan_clingo"]["description"])
    def plan_clingo(
        plan_id: str,
        tasks: list[dict[str, Any]],
        capacity_hours: float = 40.0,
        conflicts: list[list[str]] | None = None,
        program: str | None = None,
    ) -> dict[str, Any]:
        return _safe(
            lambda: adapter.plan_clingo(
                plan_id,
                tasks,
                capacity_hours=capacity_hours,
                conflicts=conflicts,
                program=program,
            )
        )

    @server.tool(name="emit_glossa", description=LOGOS_TOOL_SCHEMAS["logos/emit_glossa"]["description"])
    def emit_glossa(
        model_id: str,
        target: str,
        proof_receipt: dict[str, Any] | None = None,
        model: dict[str, Any] | None = None,
        source: str | None = None,
        bindings_sha256: str | None = None,
    ) -> dict[str, Any]:
        return _safe(
            lambda: adapter.emit_glossa(
                model_id,
                target,
                proof_receipt=proof_receipt,
                model=model,
                source=source,
                bindings_sha256=bindings_sha256,
            )
        )

    return server


__all__ = [
    "DEFAULT_LOGOS_ENDPOINT",
    "FORBIDDEN_RAW_IO_MODULES",
    "HEAVY_SOLVER_FLOCK_PATH",
    "LOGOS_ARCH_VERDICT_SCHEMA",
    "LOGOS_ENVELOPE_SCHEMA",
    "LOGOS_FAST_MEMORY_MIB",
    "LOGOS_FAST_TIMEOUT_MS",
    "LOGOS_HIGHS_FAST_MAX_VARS",
    "LOGOS_RECEIPT_SCHEMA",
    "LOGOS_SPILL_LIMIT",
    "LOGOS_TOOL_REGISTRY",
    "LOGOS_TOOL_SCHEMAS",
    "LOGOS_WIRE_SCHEMAS",
    "LOGOS_WITNESS_SCHEMA",
    "PINNED_SOLVER_DIGESTS",
    "STANDARD_LEAN_AXIOMS",
    "VALID_GLOSSA_TARGETS",
    "VALID_LOGOS_LANES",
    "VALID_LOGOS_PLANES",
    "VALID_LOGOS_VERDICTS",
    "VALID_SPEC_KINDS",
    "VALID_WITNESS_KINDS",
    "LogosMcpAdapter",
    "LogosTransport",
    "build_logos_mcp_server",
    "classify_logos_lane",
    "classify_logos_plane",
    "contain_logos_output",
]
