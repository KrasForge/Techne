"""Zero-content OpenTelemetry / Parquet flight recorder and W3C MCP trace propagation (ADR-0014 / TECHNE-112).

Implements:
- W3C ``traceparent`` / ``tracestate`` generation, parsing, child span context derivation, and
  MCP ``2026-07-28`` ``params._meta`` injection / extraction.
- Canonical ``gen_ai.*`` and ``aristoteles.*`` span attributes with strict ``OBS-INV-01``
  (Zero-Content-by-Default) enforcement: raw prompts, completions, tool arguments, and tool outputs
  are forbidden; only SHA-256 digests, byte lengths, token counts, and ``artifact://`` pointers
  may be emitted.
- Custody-tagged routing (``OBS-INV-02``): spans in ``('engagement_airgap', 'owner_private',
  'tlp_restricted')`` never forward to ``OTEL_EXPORTER_OTLP_ENDPOINT`` and write strictly to
  local ``traces.parquet`` with ``0600`` permissions.
- Automatic ``ERROR`` span escalation whenever ``aristoteles.techne.scrubber_redactions > 0``.
- Local Apache Parquet flight recorder (uses ``pyarrow`` or ``duckdb`` with zstd when installed,
  otherwise a spec-compliant pure-Python Apache Parquet v1 codec with GZIP compression so zero
  extra runtime daemons or heavy dependencies are required).
- Deterministic trajectory evaluation & scorecard generation (``aristoteles.trajectory-scorecard-v1``).
"""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import importlib
import json
import math
import os
import re
import secrets
import struct
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.request import ProxyHandler, Request, build_opener

from praxis.observability import spans as praxis_spans

TELEMETRY_SCHEMA_VERSION = "aristoteles.otel-v1"
SCORECARD_SCHEMA = "aristoteles.trajectory-scorecard-v1"

VALID_CUSTODY_CLASSES: frozenset[str] = frozenset({
    "public_reference",
    "topical_corpus",
    "engagement_airgap",
    "pdk_nda_airgap",
    "personal_vault",
    "owner_private",
    "tlp_restricted",
})
RESTRICTED_CUSTODY_CLASSES: frozenset[str] = frozenset({
    "engagement_airgap",
    "pdk_nda_airgap",
    "personal_vault",
    "owner_private",
    "tlp_restricted",
})
VALID_MCP_OUTCOMES: frozenset[str] = frozenset({
    "ok",
    "tool_error",
    "abstain",
    "protocol_error",
})
VALID_BASANOS_LEDGER_STATUSES: frozenset[str] = frozenset({
    "ran",
    "skipped",
    "degraded",
    "waived",
    "open",
    "blocked",
    "error",
})
VALID_MEV_STAGES: frozenset[str] = frozenset({
    "g0",
    "g1",
    "g2",
    "g3",
    "g4",
    "target_select",
    "econ_assay",
    "alpha_compile",
    "mev_sim",
})
VALID_MEV_GATE_STATUSES: frozenset[str] = frozenset({
    "pass",
    "fail",
    "pruned",
    "blocked",
    "degraded",
    "error",
    "needs-market",
    "CUSTODY_BLOCKED_AUDIT_SCOPE",
    "viable_alpha",
    "marginal_gas_bound",
    "dominated_by_competition",
    "honeypot_rejected",
    "gas_grief_rejected",
    "clone_bypass",
    "prompt_injection_blocked",
    "safety_proof_failed",
    "revert_rate_exceeded",
    "negative_net_ev",
    "promoted_to_modulo",
})
VALID_MEV_ARCHETYPES: frozenset[str] = frozenset({
    "LT-01",
    "LT-02",
    "LT-03",
    "LT-04",
    "LT-05",
    "LT-06",
    "NONE",
})
VALID_MORPHE_STAGES: frozenset[str] = frozenset({
    "spec_hardware",
    "rtl_synth",
    "rtl_verify",
    "formal_rtl",
    "hw_cosim",
    "phys_place_route",
    "phys_and_physics",
    "physics_sweep",
    "pcb_check",
    "silicon_audit",
    "silicon_signoff",
    "fpga_bitstream",
})
VALID_MORPHE_CUSTODY_MODES: frozenset[str] = frozenset({
    "open_pdk_local",
    "pdk_nda_airgap",
    "fpga_open_local",
    "pcb_local",
})
VALID_OIKOS_SLICES: frozenset[str] = frozenset({
    "oikos-core.slice",
    "modulo-plane.slice",
    "praxis-cells.slice",
    "oikos-solvers.slice",
})
VALID_CHORA_LANES: frozenset[str] = frozenset({
    "fast",
    "heavy",
})
VALID_CHORA_STATUSES: frozenset[str] = frozenset({
    "verified_envelope",
    "invariant_violated",
    "needs_parameters",
    "provenance_rejected",
    "budget_exceeded",
})
VALID_LOGOS_LANES: frozenset[str] = frozenset({
    "fast",
    "heavy",
})
VALID_LOGOS_PLANES: frozenset[str] = frozenset({
    "datalog",
    "opt_asp",
    "smt_rtl",
    "temporal_itp",
    "glossa",
})
VALID_LOGOS_VERDICTS: frozenset[str] = frozenset({
    "PASS",
    "VIOLATION",
    "PROVEN_UNBOUNDED",
    "VERIFIED_BOUNDED",
    "OPTIMAL_SAT",
    "REFUTED",
    "UNSAT",
    "VACUOUS_SPEC_ERROR",
    "UNSOUND_AXIOM_ERROR",
    "UNKNOWN_OR_TIMEOUT",
})
VALID_LAPLACE_LANES: frozenset[str] = frozenset({
    "fast",
    "heavy",
})
VALID_LAPLACE_OUTCOMES: frozenset[str] = frozenset({
    "REPRODUCED",
    "CLEAN",
    "SLICED",
    "VERIFIED",
    "DETONATION_CONTAINED",
    "REPLAY_DIVERGED",
    "NONDETERMINISM_LEAK_FAULT",
    "UNINITIALIZED_HW_STATE_LEAK",
    "UNKNOWN_OR_TIMEOUT",
})
VALID_CIRCUIT_BREAKER_REASONS: frozenset[str] = frozenset({
    "compile_fail_spiral",
    "cpg_slice_cursor_loop",
    "invariant_repair_blind_retry",
})
VERIFICATION_TOOLS: frozenset[str] = frozenset({
    "noesis/verify",
    "logos/check",
    "logos/check_arch",
    "logos/check_lean",
    "logos/verify_spec",
    "laplace/replay",
    "laplace/inspect_slice",
    "laplace/probe_fault_schedule",
    "laplace/replay_bundle",
    "laplace/run_hw_cosim",
})
ABSTAIN_MARKERS: frozenset[str] = frozenset({
    "ABSTAIN",
    "UNKNOWN_OR_TIMEOUT",
    "abstain",
    "unknown_or_timeout",
    "needs_parameters",
    "needs-parameters",
})

FORBIDDEN_CONTENT_KEYS: frozenset[str] = frozenset({
    "gen_ai.prompt",
    "gen_ai.completion",
    "gen_ai.content.prompt",
    "gen_ai.content.completion",
    "gen_ai.input.messages",
    "gen_ai.output.messages",
    "gen_ai.system_instructions",
    "gen_ai.tool.call.arguments",
    "gen_ai.tool.call.result",
    "prompt",
    "completion",
    "raw_prompt",
    "raw_completion",
    "tool.arguments",
    "tool.output",
    "mcp.tool.arguments",
    "mcp.tool.output",
    "mcp.request.body",
    "mcp.response.body",
    "body",
    "content",
    "text",
    "message",
    "aristoteles.mev.contract_address",
    "aristoteles.mev.alpha_params",
    "aristoteles.mev.private_key",
    "aristoteles.mev.relay_credential",
    "aristoteles.morphe.nda_pdk_name",
    "aristoteles.morphe.proprietary_rtl_source",
    "aristoteles.life.journal_title",
    "aristoteles.life.raw_prompt_snippet",
    "aristoteles.oikos.raw_file_path",
    "aristoteles.career.employer_name",
    "aristoteles.career.apply_url",
    "aristoteles.career.candidate_pii",
    "aristoteles.career.screening_answer_text",
    "aristoteles.career.cover_letter_body",
    "aristoteles.chora.raw_model",
    "aristoteles.chora.raw_trajectory",
    "aristoteles.chora.raw_csr_payload",
    "aristoteles.chora.trajectory_table",
    "aristoteles.logos.raw_spec",
    "aristoteles.logos.raw_proof",
    "aristoteles.logos.raw_source",
    "aristoteles.logos.raw_facts",
    "aristoteles.logos.raw_witness",
    "aristoteles.laplace.raw_memory",
    "aristoteles.laplace.raw_guest_memory",
    "aristoteles.laplace.raw_stack",
    "aristoteles.laplace.raw_code",
    "aristoteles.laplace.raw_registers",
    "aristoteles.laplace.raw_transcript",
})

CANONICAL_ATTRIBUTE_KEYS: frozenset[str] = frozenset({
    "gen_ai.system",
    "gen_ai.request.model",
    "gen_ai.usage.input_tokens",
    "gen_ai.usage.output_tokens",
    "gen_ai.usage.cache_read_input_tokens",
    "gen_ai.response.finish_reasons",
    "aristoteles.praxis.process_id",
    "aristoteles.praxis.node_id",
    "aristoteles.praxis.attempt_id",
    "aristoteles.techne.profile",
    "aristoteles.techne.phase",
    "aristoteles.techne.prefix_cache_hit",
    "aristoteles.techne.spill_bytes",
    "aristoteles.techne.scrubber_redactions",
    "aristoteles.techne.turn",
    "aristoteles.techne.cost_usd",
    "aristoteles.techne.input_bytes",
    "aristoteles.techne.output_bytes",
    "aristoteles.techne.prompt_sha256",
    "aristoteles.techne.completion_sha256",
    "aristoteles.techne.circuit_breaker_tripped",
    "aristoteles.techne.circuit_breaker_reason_code",
    "aristoteles.techne.circuit_breaker_streak_count",
    "aristoteles.quota.pool_id",
    "aristoteles.quota.model_id",
    "aristoteles.quota.remaining_5h_pct",
    "aristoteles.quota.remaining_weekly_pct",
    "aristoteles.quota.spillover_triggered",
    "aristoteles.quota.parked_until_epoch_sec",
    "aristoteles.oikos.flock_wait_ms",
    "aristoteles.oikos.heavy_solver_flock_wait_ms",
    "aristoteles.oikos.slice_name",
    "aristoteles.oikos.memory_usage_mib",
    "aristoteles.oikos.psi_some_avg10",
    "aristoteles.oikos.otlp_schema_violation_count",
    "aristoteles.custody.class",
    "aristoteles.artifact.sha256",
    "aristoteles.artifact.uri",
    "aristoteles.tool.name",
    "aristoteles.tool.arguments_sha256",
    "aristoteles.basanos.phase",
    "aristoteles.basanos.tool",
    "aristoteles.basanos.ledger_status",
    "aristoteles.mev.stage",
    "aristoteles.mev.gate_status",
    "aristoteles.mev.candidates_in",
    "aristoteles.mev.candidates_out",
    "aristoteles.mev.archetype",
    "aristoteles.morphe.stage",
    "aristoteles.morphe.slack_ns",
    "aristoteles.morphe.cell_count",
    "aristoteles.morphe.drc_count",
    "aristoteles.morphe.lvs_count",
    "aristoteles.morphe.solver_runtime_ms",
    "aristoteles.morphe.custody_mode",
    "aristoteles.chora.lane",
    "aristoteles.chora.status",
    "aristoteles.chora.trajectories",
    "aristoteles.chora.model_sha256",
    "aristoteles.chora.output_sha256",
    "aristoteles.logos.lane",
    "aristoteles.logos.verdict",
    "aristoteles.logos.plane",
    "aristoteles.logos.input_sha256",
    "aristoteles.logos.output_sha256",
    "aristoteles.laplace.lane",
    "aristoteles.laplace.slice_name",
    "aristoteles.laplace.outcome",
    "aristoteles.laplace.epochs_diverged",
    "aristoteles.laplace.heavy_flock_wait_ms",
    "aristoteles.laplace.target_sha256",
    "aristoteles.laplace.schedule_sha256",
    "mcp.method.name",
    "mcp.tool.outcome",
})

_TRACEPARENT_RE = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_ARTIFACT_URI_RE = re.compile(r"^artifact://[0-9a-f]{64}(?:#(?:lines|bytes)=\d+\.\.\d+)?$")
_BASANOS_PHASE_RE = re.compile(r"^p(?:[0-9]|10)$")
_BASANOS_TOOL_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,63}$")
_OTLP_KIND_MAP: dict[str, int] = {"INTERNAL": 1, "SERVER": 2, "CLIENT": 3}
_OTLP_STATUS_MAP: dict[str, int] = {"UNSET": 0, "OK": 1, "ERROR": 2}
_EXPORT_TIMEOUT_S = 5.0


class TelemetryInvariantError(ValueError):
    """Fail-closed violation of an ADR-0014 observability invariant."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def sha256_hex(value: Any) -> str:
    """Deterministic SHA-256 hex digest for bytes, str, or JSON-serializable structures."""
    if isinstance(value, bytes):
        raw = value
    elif isinstance(value, str):
        raw = value.encode("utf-8")
    else:
        raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def is_restricted_custody(custody_class: str) -> bool:
    """OBS-INV-02: restricted or unknown custody classes never leave the local flight recorder."""
    return custody_class not in VALID_CUSTODY_CLASSES or custody_class in RESTRICTED_CUSTODY_CLASSES


def validate_custody_class(custody_class: str) -> str:
    if custody_class not in VALID_CUSTODY_CLASSES:
        raise TelemetryInvariantError("obs_inv_02_invalid_custody_class", custody_class)
    return custody_class


def validate_attribute(key: str, value: Any) -> Any:
    """Enforce OBS-INV-01 (Zero-Content-by-Default) and canonical attribute schema."""
    if key in FORBIDDEN_CONTENT_KEYS:
        raise TelemetryInvariantError("obs_inv_01_forbidden_content_attribute", key)
    if key not in CANONICAL_ATTRIBUTE_KEYS:
        raise TelemetryInvariantError("obs_inv_01_unregistered_attribute", key)
    if key == "aristoteles.custody.class":
        if not isinstance(value, str):
            raise TelemetryInvariantError("obs_inv_02_invalid_custody_class", repr(value))
        return validate_custody_class(value)
    if key == "mcp.tool.outcome":
        if not isinstance(value, str) or value not in VALID_MCP_OUTCOMES:
            raise TelemetryInvariantError("invalid_mcp_tool_outcome", repr(value))
        return value
    if key == "aristoteles.basanos.phase":
        if not isinstance(value, str) or not _BASANOS_PHASE_RE.fullmatch(value):
            raise TelemetryInvariantError("invalid_basanos_phase", repr(value))
        return value
    if key == "aristoteles.basanos.tool":
        if not isinstance(value, str) or not _BASANOS_TOOL_RE.fullmatch(value):
            raise TelemetryInvariantError("invalid_basanos_tool", repr(value))
        return value
    if key == "aristoteles.basanos.ledger_status":
        if not isinstance(value, str) or value not in VALID_BASANOS_LEDGER_STATUSES:
            raise TelemetryInvariantError("invalid_basanos_ledger_status", repr(value))
        return value
    if key == "aristoteles.mev.stage":
        if not isinstance(value, str) or value not in VALID_MEV_STAGES:
            raise TelemetryInvariantError("invalid_mev_stage", repr(value))
        return value
    if key == "aristoteles.mev.gate_status":
        if not isinstance(value, str) or value not in VALID_MEV_GATE_STATUSES:
            raise TelemetryInvariantError("invalid_mev_gate_status", repr(value))
        return value
    if key == "aristoteles.mev.archetype":
        if not isinstance(value, str) or value not in VALID_MEV_ARCHETYPES:
            raise TelemetryInvariantError("invalid_mev_archetype", repr(value))
        return value
    if key == "aristoteles.morphe.stage":
        if not isinstance(value, str) or value not in VALID_MORPHE_STAGES:
            raise TelemetryInvariantError("invalid_morphe_stage", repr(value))
        return value
    if key == "aristoteles.morphe.custody_mode":
        if not isinstance(value, str) or value not in VALID_MORPHE_CUSTODY_MODES:
            raise TelemetryInvariantError("invalid_morphe_custody_mode", repr(value))
        return value
    if key == "aristoteles.oikos.slice_name":
        if not isinstance(value, str) or value not in VALID_OIKOS_SLICES:
            raise TelemetryInvariantError("invalid_oikos_slice_name", repr(value))
        return value
    if key == "aristoteles.chora.lane":
        if not isinstance(value, str) or value not in VALID_CHORA_LANES:
            raise TelemetryInvariantError("invalid_chora_lane", repr(value))
        return value
    if key == "aristoteles.chora.status":
        if not isinstance(value, str) or value not in VALID_CHORA_STATUSES:
            raise TelemetryInvariantError("invalid_chora_status", repr(value))
        return value
    if key == "aristoteles.logos.lane":
        if not isinstance(value, str) or value not in VALID_LOGOS_LANES:
            raise TelemetryInvariantError("invalid_logos_lane", repr(value))
        return value
    if key == "aristoteles.logos.plane":
        if not isinstance(value, str) or value not in VALID_LOGOS_PLANES:
            raise TelemetryInvariantError("invalid_logos_plane", repr(value))
        return value
    if key == "aristoteles.logos.verdict":
        if not isinstance(value, str) or value not in VALID_LOGOS_VERDICTS:
            raise TelemetryInvariantError("invalid_logos_verdict", repr(value))
        return value
    if key == "aristoteles.laplace.lane":
        if not isinstance(value, str) or value not in VALID_LAPLACE_LANES:
            raise TelemetryInvariantError("invalid_laplace_lane", repr(value))
        return value
    if key == "aristoteles.laplace.slice_name":
        if not isinstance(value, str) or value not in VALID_OIKOS_SLICES:
            raise TelemetryInvariantError("invalid_laplace_slice_name", repr(value))
        return value
    if key == "aristoteles.laplace.outcome":
        if not isinstance(value, str) or value not in VALID_LAPLACE_OUTCOMES:
            raise TelemetryInvariantError("invalid_laplace_outcome", repr(value))
        return value
    if key in (
        "aristoteles.artifact.sha256",
        "aristoteles.tool.arguments_sha256",
        "aristoteles.techne.prompt_sha256",
        "aristoteles.techne.completion_sha256",
        "aristoteles.chora.model_sha256",
        "aristoteles.chora.output_sha256",
        "aristoteles.logos.input_sha256",
        "aristoteles.logos.output_sha256",
        "aristoteles.laplace.target_sha256",
        "aristoteles.laplace.schedule_sha256",
    ):
        if not isinstance(value, str) or not _HEX64_RE.fullmatch(value):
            raise TelemetryInvariantError("obs_inv_01_invalid_sha256_digest", key)
        return value
    if key == "aristoteles.artifact.uri":
        if not isinstance(value, str) or not _ARTIFACT_URI_RE.fullmatch(value):
            raise TelemetryInvariantError("obs_inv_01_invalid_artifact_uri", key)
        return value
    if key == "gen_ai.response.finish_reasons":
        if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
            return list(value)
        raise TelemetryInvariantError("invalid_finish_reasons", repr(value))
    if key == "aristoteles.techne.circuit_breaker_reason_code":
        if not isinstance(value, str) or value not in VALID_CIRCUIT_BREAKER_REASONS:
            raise TelemetryInvariantError("invalid_circuit_breaker_reason_code", repr(value))
        return value
    if key in ("aristoteles.techne.prefix_cache_hit", "aristoteles.techne.circuit_breaker_tripped",
               "aristoteles.quota.spillover_triggered"):
        if not isinstance(value, bool):
            raise TelemetryInvariantError("invalid_bool_attribute", repr(value))
        return value
    if key in (
        "gen_ai.usage.input_tokens",
        "gen_ai.usage.output_tokens",
        "gen_ai.usage.cache_read_input_tokens",
        "aristoteles.techne.spill_bytes",
        "aristoteles.techne.scrubber_redactions",
        "aristoteles.techne.turn",
        "aristoteles.techne.input_bytes",
        "aristoteles.techne.output_bytes",
        "aristoteles.techne.circuit_breaker_streak_count",
        "aristoteles.oikos.flock_wait_ms",
        "aristoteles.oikos.heavy_solver_flock_wait_ms",
        "aristoteles.oikos.otlp_schema_violation_count",
        "aristoteles.mev.candidates_in",
        "aristoteles.mev.candidates_out",
        "aristoteles.morphe.cell_count",
        "aristoteles.morphe.drc_count",
        "aristoteles.morphe.lvs_count",
        "aristoteles.morphe.solver_runtime_ms",
        "aristoteles.chora.trajectories",
        "aristoteles.laplace.epochs_diverged",
        "aristoteles.laplace.heavy_flock_wait_ms",
        "aristoteles.quota.parked_until_epoch_sec",
    ):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise TelemetryInvariantError("invalid_int_attribute", key)
        return value
    if key == "aristoteles.morphe.slack_ns":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise TelemetryInvariantError("invalid_float_attribute", key)
        return float(value)
    if key in ("aristoteles.quota.remaining_5h_pct", "aristoteles.quota.remaining_weekly_pct"):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.0 <= float(value) <= 100.0:
            raise TelemetryInvariantError("invalid_float_attribute", key)
        return float(value)
    if key == "aristoteles.oikos.psi_some_avg10":
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            or not (0.0 <= float(value) <= 100.0)
        ):
            raise TelemetryInvariantError("invalid_psi_attribute", key)
        return float(value)
    if key in ("aristoteles.techne.cost_usd", "aristoteles.oikos.memory_usage_mib"):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or value < 0:
            raise TelemetryInvariantError("invalid_float_attribute", key)
        return float(value)
    if key == "aristoteles.praxis.attempt_id":
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise TelemetryInvariantError("invalid_attempt_id", repr(value))
        if isinstance(value, str) and value.isdigit():
            return int(value)
        return value
    if not isinstance(value, str):
        raise TelemetryInvariantError("invalid_string_attribute", key)
    return value


def scrub_span_attributes(raw_attributes: Mapping[str, Any]) -> tuple[dict[str, Any], int]:
    """ADR-0014 / SAB-OPS-04 span schema scrubber: drop non-allowlisted or forbidden attributes
    and record dropped violations in ``aristoteles.oikos.otlp_schema_violation_count``."""
    cleaned: dict[str, Any] = {}
    violations = 0
    for key, value in raw_attributes.items():
        try:
            cleaned[key] = validate_attribute(key, value)
        except TelemetryInvariantError:
            violations += 1
    if violations > 0:
        existing = int(cleaned.get("aristoteles.oikos.otlp_schema_violation_count", 0) or 0)
        cleaned["aristoteles.oikos.otlp_schema_violation_count"] = existing + violations
    return cleaned, violations


@dataclass(frozen=True)
class W3CTraceContext:
    """W3C Trace Context (version 00) carrier with optional ``tracestate``."""

    trace_id: str
    span_id: str
    trace_flags: int = 1
    tracestate: str | None = None

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[0-9a-f]{32}", self.trace_id) or int(self.trace_id, 16) == 0:
            raise ValueError("invalid_w3c_trace_id")
        if not re.fullmatch(r"[0-9a-f]{16}", self.span_id) or int(self.span_id, 16) == 0:
            raise ValueError("invalid_w3c_span_id")
        if not 0 <= self.trace_flags <= 0xFF:
            raise ValueError("invalid_w3c_trace_flags")

    @property
    def sampled(self) -> bool:
        return bool(self.trace_flags & 1)

    @property
    def traceparent(self) -> str:
        return f"00-{self.trace_id}-{self.span_id}-{self.trace_flags:02x}"

    @classmethod
    def new_root(cls, *, sampled: bool = True, tracestate: str | None = None) -> W3CTraceContext:
        return cls(
            trace_id=secrets.token_hex(16),
            span_id=secrets.token_hex(8),
            trace_flags=1 if sampled else 0,
            tracestate=tracestate,
        )

    def child(self, *, sampled: bool | None = None, tracestate: str | None = None) -> W3CTraceContext:
        flags = self.trace_flags if sampled is None else (1 if sampled else 0)
        return W3CTraceContext(
            trace_id=self.trace_id,
            span_id=secrets.token_hex(8),
            trace_flags=flags,
            tracestate=self.tracestate if tracestate is None else tracestate,
        )

    @classmethod
    def parse_traceparent(cls, header: str, *, tracestate: str | None = None) -> W3CTraceContext | None:
        raw = header.strip()
        if len(raw) != 55:
            return None
        match = _TRACEPARENT_RE.fullmatch(raw)
        if match is None or match[1] != "00":
            return None
        trace_id, span_id, flags_hex = match[2], match[3], match[4]
        if int(trace_id, 16) == 0 or int(span_id, 16) == 0:
            return None
        return cls(trace_id=trace_id, span_id=span_id, trace_flags=int(flags_hex, 16), tracestate=tracestate)

    def to_mcp_meta(self, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Serialize W3C trace headers for MCP ``2026-07-28`` ``params._meta``."""
        meta: dict[str, Any] = dict(extra) if extra is not None else {}
        meta["traceparent"] = self.traceparent
        if self.tracestate:
            meta["tracestate"] = self.tracestate
        return meta


_current_ctx: ContextVar[W3CTraceContext | None] = ContextVar("techne_w3c_trace_ctx", default=None)


def current_trace_context() -> W3CTraceContext | None:
    """Return active Techne W3C trace context, falling back to Praxis HTTP span context if present."""
    ctx = _current_ctx.get()
    if ctx is not None:
        return ctx
    praxis_ctx = praxis_spans.current()
    if praxis_ctx is not None:
        return W3CTraceContext(
            trace_id=praxis_ctx.trace_id,
            span_id=praxis_ctx.span_id,
            trace_flags=1 if praxis_ctx.sampled else 0,
        )
    return None


@contextmanager
def trace_context_scope(ctx: W3CTraceContext | None) -> Iterator[W3CTraceContext | None]:
    token = _current_ctx.set(ctx)
    try:
        yield ctx
    finally:
        _current_ctx.reset(token)


def inject_mcp_meta(params: Mapping[str, Any], ctx: W3CTraceContext) -> dict[str, Any]:
    """Return a copy of JSON-RPC ``params`` with ``params._meta.traceparent`` (and ``tracestate``) injected."""
    out = dict(params)
    existing_meta = out.get("_meta")
    base_meta = dict(existing_meta) if isinstance(existing_meta, Mapping) else {}
    out["_meta"] = ctx.to_mcp_meta(base_meta)
    return out


def extract_mcp_meta(params: Mapping[str, Any]) -> W3CTraceContext | None:
    """Extract a W3C ``traceparent`` / ``tracestate`` from MCP JSON-RPC ``params._meta``."""
    meta = params.get("_meta")
    if not isinstance(meta, Mapping):
        return None
    raw_tp = meta.get("traceparent")
    if not isinstance(raw_tp, str):
        return None
    raw_ts = meta.get("tracestate")
    tracestate = raw_ts if isinstance(raw_ts, str) and raw_ts.strip() else None
    return W3CTraceContext.parse_traceparent(raw_tp, tracestate=tracestate)


def classify_mcp_outcome(payload: Any, *, is_error: bool = False, protocol_error: bool = False) -> str:
    """Map an MCP tool invocation result to ADR-0014's four disjoint ``mcp.tool.outcome`` states."""
    if protocol_error:
        return "protocol_error"
    if is_error:
        return "tool_error"
    if isinstance(payload, Mapping):
        if payload.get("abstain") is True:
            return "abstain"
        for key in ("status", "verdict", "outcome", "decision", "result"):
            val = payload.get(key)
            if isinstance(val, str) and val in ABSTAIN_MARKERS:
                return "abstain"
    elif isinstance(payload, str) and payload.strip() in ABSTAIN_MARKERS:
        return "abstain"
    return "ok"


@dataclass
class TelemetrySpan:
    """Zero-content OTLP / Parquet span record."""

    name: str
    kind: str
    context: W3CTraceContext
    parent_span_id: str | None
    attributes: dict[str, Any] = field(default_factory=dict)
    status: str = "OK"
    status_message: str | None = None
    start_time_unix_nano: int = field(default_factory=time.time_ns)
    end_time_unix_nano: int = 0

    def __post_init__(self) -> None:
        validated: dict[str, Any] = {}
        for k, v in self.attributes.items():
            validated[k] = validate_attribute(k, v)
        self.attributes = validated
        self._apply_status_invariants()

    def _apply_status_invariants(self) -> None:
        redactions = int(self.attributes.get("aristoteles.techne.scrubber_redactions", 0) or 0)
        if redactions > 0:
            self.status = "ERROR"
            self.status_message = "scrubber_redaction_triggered"
        outcome = self.attributes.get("mcp.tool.outcome")
        if outcome in ("tool_error", "protocol_error") and self.status != "ERROR":
            self.status = "ERROR"
            self.status_message = str(outcome)

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = validate_attribute(key, value)
        self._apply_status_invariants()

    def finish(self, end_time_unix_nano: int | None = None) -> None:
        self.end_time_unix_nano = time.time_ns() if end_time_unix_nano is None else end_time_unix_nano
        self._apply_status_invariants()

    @property
    def custody_class(self) -> str:
        return str(self.attributes.get("aristoteles.custody.class", "public_reference"))

    def to_otlp(self) -> dict[str, Any]:
        """Serialize to standard OTLP/HTTP JSON span structure."""
        otlp_attrs: list[dict[str, Any]] = []
        for key, value in sorted(self.attributes.items()):
            otlp_attrs.append({"key": key, "value": _otlp_any_value(value)})
        status_obj: dict[str, Any] = {"code": _OTLP_STATUS_MAP.get(self.status, 0)}
        if self.status_message:
            status_obj["message"] = self.status_message
        span_dict: dict[str, Any] = {
            "traceId": self.context.trace_id,
            "spanId": self.context.span_id,
            "name": self.name,
            "kind": _OTLP_KIND_MAP.get(self.kind, 1),
            "startTimeUnixNano": str(self.start_time_unix_nano),
            "endTimeUnixNano": str(self.end_time_unix_nano or self.start_time_unix_nano),
            "attributes": otlp_attrs,
            "status": status_obj,
        }
        if self.parent_span_id is not None:
            span_dict["parentSpanId"] = self.parent_span_id
        if self.context.tracestate:
            span_dict["traceState"] = self.context.tracestate
        return span_dict

    def to_row(self) -> dict[str, Any]:
        """Flatten span into canonical typed ``traces.parquet`` row."""
        end_ns = self.end_time_unix_nano or self.start_time_unix_nano
        attrs = self.attributes
        finish_reasons = attrs.get("gen_ai.response.finish_reasons")
        attempt_val = attrs.get("aristoteles.praxis.attempt_id")
        return {
            "trace_id": self.context.trace_id,
            "span_id": self.context.span_id,
            "parent_span_id": self.parent_span_id,
            "traceparent": self.context.traceparent,
            "tracestate": self.context.tracestate,
            "name": self.name,
            "kind": self.kind,
            "status": self.status,
            "status_message": self.status_message,
            "start_time_unix_nano": int(self.start_time_unix_nano),
            "end_time_unix_nano": int(end_ns),
            "duration_ms": max((end_ns - self.start_time_unix_nano) / 1_000_000.0, 0.0),
            "gen_ai_system": attrs.get("gen_ai.system"),
            "gen_ai_request_model": attrs.get("gen_ai.request.model"),
            "gen_ai_usage_input_tokens": attrs.get("gen_ai.usage.input_tokens"),
            "gen_ai_usage_output_tokens": attrs.get("gen_ai.usage.output_tokens"),
            "gen_ai_usage_cache_read_input_tokens": attrs.get("gen_ai.usage.cache_read_input_tokens"),
            "gen_ai_response_finish_reasons": (
                json.dumps(finish_reasons, separators=(",", ":")) if finish_reasons is not None else None
            ),
            "aristoteles_praxis_process_id": attrs.get("aristoteles.praxis.process_id"),
            "aristoteles_praxis_node_id": attrs.get("aristoteles.praxis.node_id"),
            "aristoteles_praxis_attempt_id": str(attempt_val) if attempt_val is not None else None,
            "aristoteles_techne_profile": attrs.get("aristoteles.techne.profile"),
            "aristoteles_techne_phase": attrs.get("aristoteles.techne.phase"),
            "aristoteles_techne_prefix_cache_hit": attrs.get("aristoteles.techne.prefix_cache_hit"),
            "aristoteles_techne_spill_bytes": attrs.get("aristoteles.techne.spill_bytes"),
            "aristoteles_techne_scrubber_redactions": attrs.get("aristoteles.techne.scrubber_redactions"),
            "aristoteles_oikos_flock_wait_ms": attrs.get("aristoteles.oikos.flock_wait_ms"),
            "aristoteles_custody_class": self.custody_class,
            "aristoteles_artifact_sha256": attrs.get("aristoteles.artifact.sha256"),
            "aristoteles_tool_arguments_sha256": attrs.get("aristoteles.tool.arguments_sha256"),
            "mcp_tool_outcome": attrs.get("mcp.tool.outcome"),
            "attributes_json": json.dumps(attrs, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
        }


def _otlp_any_value(value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, (list, tuple)):
        return {"arrayValue": {"values": [_otlp_any_value(v) for v in value]}}
    return {"stringValue": str(value)}


# ---------------------------------------------------------------------------
# Apache Parquet Column Schema & Pure-Python Parquet v1 Codec (with pyarrow/duckdb fast paths)
# ---------------------------------------------------------------------------

PARQUET_COLUMNS: tuple[tuple[str, str], ...] = (
    ("trace_id", "string"),
    ("span_id", "string"),
    ("parent_span_id", "string"),
    ("traceparent", "string"),
    ("tracestate", "string"),
    ("name", "string"),
    ("kind", "string"),
    ("status", "string"),
    ("status_message", "string"),
    ("start_time_unix_nano", "int64"),
    ("end_time_unix_nano", "int64"),
    ("duration_ms", "double"),
    ("gen_ai_system", "string"),
    ("gen_ai_request_model", "string"),
    ("gen_ai_usage_input_tokens", "int64"),
    ("gen_ai_usage_output_tokens", "int64"),
    ("gen_ai_usage_cache_read_input_tokens", "int64"),
    ("gen_ai_response_finish_reasons", "string"),
    ("aristoteles_praxis_process_id", "string"),
    ("aristoteles_praxis_node_id", "string"),
    ("aristoteles_praxis_attempt_id", "string"),
    ("aristoteles_techne_profile", "string"),
    ("aristoteles_techne_phase", "string"),
    ("aristoteles_techne_prefix_cache_hit", "bool"),
    ("aristoteles_techne_spill_bytes", "int64"),
    ("aristoteles_techne_scrubber_redactions", "int64"),
    ("aristoteles_oikos_flock_wait_ms", "int64"),
    ("aristoteles_custody_class", "string"),
    ("aristoteles_artifact_sha256", "string"),
    ("aristoteles_tool_arguments_sha256", "string"),
    ("mcp_tool_outcome", "string"),
    ("attributes_json", "string"),
)

_PARQUET_MAGIC = b"PAR1"
# Parquet Thrift physical types
_PQ_BOOLEAN = 0
_PQ_INT64 = 2
_PQ_DOUBLE = 5
_PQ_BYTE_ARRAY = 6
# Parquet Thrift enums
_PQ_UTF8 = 0
_PQ_OPTIONAL = 1
_PQ_PLAIN = 0
_PQ_RLE = 3
_PQ_CODEC_UNCOMPRESSED = 0
_PQ_CODEC_GZIP = 2
_PQ_PAGE_DATA = 0
# Thrift Compact Protocol wire types
_TC_I16 = 4
_TC_I32 = 5
_TC_I64 = 6
_TC_BINARY = 8
_TC_LIST = 9
_TC_STRUCT = 12


def _uvarint_encode(n: int) -> bytes:
    out = bytearray()
    while n >= 0x80:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def _uvarint_decode(buf: memoryview, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7


def _zz32(n: int) -> int:
    return ((n << 1) ^ (n >> 31)) & 0xFFFFFFFF


def _zz64(n: int) -> int:
    return ((n << 1) ^ (n >> 63)) & 0xFFFFFFFFFFFFFFFF


def _unzz(u: int) -> int:
    return (u >> 1) ^ -(u & 1)


class _CompactWriter:
    """Minimal Thrift TCompactProtocol encoder for Apache Parquet PageHeader & FileMetaData."""

    def __init__(self) -> None:
        self.buf = bytearray()
        self._stack: list[int] = [0]

    def _field(self, field_id: int, wire_type: int) -> None:
        delta = field_id - self._stack[-1]
        if 1 <= delta <= 15:
            self.buf.append((delta << 4) | wire_type)
        else:
            self.buf.append(wire_type)
            self.buf.extend(_uvarint_encode(_zz32(field_id)))
        self._stack[-1] = field_id

    def begin_struct(self, field_id: int) -> None:
        self._field(field_id, _TC_STRUCT)
        self._stack.append(0)

    def end_struct(self) -> None:
        self.buf.append(0)
        self._stack.pop()

    def write_i32(self, field_id: int, value: int) -> None:
        self._field(field_id, _TC_I32)
        self.buf.extend(_uvarint_encode(_zz32(value)))

    def write_i64(self, field_id: int, value: int) -> None:
        self._field(field_id, _TC_I64)
        self.buf.extend(_uvarint_encode(_zz64(value)))

    def write_str(self, field_id: int, value: str) -> None:
        raw = value.encode("utf-8")
        self._field(field_id, _TC_BINARY)
        self.buf.extend(_uvarint_encode(len(raw)))
        self.buf.extend(raw)

    def write_list_header(self, field_id: int, elem_type: int, count: int) -> None:
        self._field(field_id, _TC_LIST)
        if count < 15:
            self.buf.append((count << 4) | elem_type)
        else:
            self.buf.append(0xF0 | elem_type)
            self.buf.extend(_uvarint_encode(count))

    def write_i32_list(self, field_id: int, values: Sequence[int]) -> None:
        self.write_list_header(field_id, _TC_I32, len(values))
        for v in values:
            self.buf.extend(_uvarint_encode(_zz32(v)))

    def write_str_list(self, field_id: int, values: Sequence[str]) -> None:
        self.write_list_header(field_id, _TC_BINARY, len(values))
        for v in values:
            raw = v.encode("utf-8")
            self.buf.extend(_uvarint_encode(len(raw)))
            self.buf.extend(raw)

    def begin_list_elem_struct(self) -> None:
        self._stack.append(0)

    def finish(self) -> bytes:
        self.buf.append(0)
        return bytes(self.buf)


class _CompactReader:
    """Minimal Thrift TCompactProtocol decoder for Apache Parquet PageHeader & FileMetaData."""

    def __init__(self, data: bytes, pos: int = 0) -> None:
        self.view = memoryview(data)
        self.pos = pos

    def read_struct(self) -> dict[int, Any]:
        fields: dict[int, Any] = {}
        last_id = 0
        while True:
            header = self.view[self.pos]
            self.pos += 1
            if header == 0:
                return fields
            delta = (header >> 4) & 0x0F
            wire_type = header & 0x0F
            if delta == 0:
                raw_id, self.pos = _uvarint_decode(self.view, self.pos)
                field_id = _unzz(raw_id)
            else:
                field_id = last_id + delta
            last_id = field_id
            fields[field_id] = self._read_value(wire_type)

    def _read_value(self, wire_type: int) -> Any:
        if wire_type == 1:
            return True
        if wire_type == 2:
            return False
        if wire_type == 3:
            val = self.view[self.pos]
            self.pos += 1
            return val
        if wire_type in (_TC_I16, _TC_I32, _TC_I64):
            raw, self.pos = _uvarint_decode(self.view, self.pos)
            return _unzz(raw)
        if wire_type == 7:
            val_d = struct.unpack_from("<d", self.view, self.pos)[0]
            self.pos += 8
            return val_d
        if wire_type == _TC_BINARY:
            length, self.pos = _uvarint_decode(self.view, self.pos)
            chunk = bytes(self.view[self.pos : self.pos + length])
            self.pos += length
            return chunk
        if wire_type in (_TC_LIST, 10):
            hdr = self.view[self.pos]
            self.pos += 1
            size = (hdr >> 4) & 0x0F
            elem_type = hdr & 0x0F
            if size == 15:
                size, self.pos = _uvarint_decode(self.view, self.pos)
            return [self._read_value(elem_type) for _ in range(size)]
        if wire_type == _TC_STRUCT:
            return self.read_struct()
        raise ValueError(f"unsupported_thrift_wire_type:{wire_type}")


def _encode_def_levels_rle(levels: Sequence[int]) -> bytes:
    """Encode 1-bit definition levels using Parquet RLE/bit-packed hybrid with 4-byte length prefix."""
    if not levels:
        return struct.pack("<I", 0)
    payload = bytearray()
    i = 0
    n = len(levels)
    while i < n:
        val = levels[i]
        run = 1
        while i + run < n and levels[i + run] == val:
            run += 1
        payload.extend(_uvarint_encode(run << 1))
        payload.append(val & 1)
        i += run
    return struct.pack("<I", len(payload)) + bytes(payload)


def _decode_def_levels_rle(data: bytes, count: int) -> tuple[list[int], int]:
    """Decode Parquet v1 length-prefixed RLE/bit-packed 1-bit definition levels."""
    if count == 0:
        return [], 4
    rle_len = struct.unpack_from("<I", data, 0)[0]
    end = 4 + rle_len
    view = memoryview(data)
    pos = 4
    levels: list[int] = []
    while pos < end and len(levels) < count:
        header, pos = _uvarint_decode(view, pos)
        if (header & 1) == 0:
            run_len = header >> 1
            val = view[pos]
            pos += 1
            levels.extend([val] * min(run_len, count - len(levels)))
        else:
            num_groups = header >> 1
            for _ in range(num_groups):
                byte = view[pos]
                pos += 1
                for bit in range(8):
                    if len(levels) < count:
                        levels.append((byte >> bit) & 1)
    return levels, end


def _encode_plain_column(kind: str, values: Sequence[Any]) -> tuple[bytes, int]:
    """Encode an OPTIONAL column's definition levels + PLAIN values; return (page_bytes, pq_type)."""
    levels = [0 if v is None else 1 for v in values]
    present = [v for v in values if v is not None]
    out = bytearray(_encode_def_levels_rle(levels))
    if kind == "string":
        for v in present:
            raw = str(v).encode("utf-8")
            out.extend(struct.pack("<I", len(raw)))
            out.extend(raw)
        return bytes(out), _PQ_BYTE_ARRAY
    if kind == "int64":
        for v in present:
            out.extend(struct.pack("<q", int(v)))
        return bytes(out), _PQ_INT64
    if kind == "double":
        for v in present:
            out.extend(struct.pack("<d", float(v)))
        return bytes(out), _PQ_DOUBLE
    if kind == "bool":
        byte_val = 0
        bit_idx = 0
        for v in present:
            if v:
                byte_val |= 1 << bit_idx
            bit_idx += 1
            if bit_idx == 8:
                out.append(byte_val)
                byte_val = 0
                bit_idx = 0
        if bit_idx > 0:
            out.append(byte_val)
        return bytes(out), _PQ_BOOLEAN
    raise ValueError(f"unsupported_parquet_column_kind:{kind}")


def _decode_plain_column(pq_type: int, data: bytes, num_values: int) -> list[Any]:
    levels, pos = _decode_def_levels_rle(data, num_values)
    out: list[Any] = []
    bool_byte_pos = pos
    bool_bit_idx = 0
    for lvl in levels:
        if lvl == 0:
            out.append(None)
            continue
        if pq_type == _PQ_BYTE_ARRAY:
            length = struct.unpack_from("<I", data, pos)[0]
            pos += 4
            out.append(data[pos : pos + length].decode("utf-8"))
            pos += length
        elif pq_type == _PQ_INT64:
            out.append(struct.unpack_from("<q", data, pos)[0])
            pos += 8
        elif pq_type == _PQ_DOUBLE:
            out.append(struct.unpack_from("<d", data, pos)[0])
            pos += 8
        elif pq_type == _PQ_BOOLEAN:
            bit = (data[bool_byte_pos] >> bool_bit_idx) & 1
            out.append(bool(bit))
            bool_bit_idx += 1
            if bool_bit_idx == 8:
                bool_bit_idx = 0
                bool_byte_pos += 1
        else:
            raise ValueError(f"unsupported_parquet_physical_type:{pq_type}")
    return out


def _encode_page_header(num_values: int, uncompressed_size: int, compressed_size: int) -> bytes:
    w = _CompactWriter()
    w.write_i32(1, _PQ_PAGE_DATA)
    w.write_i32(2, uncompressed_size)
    w.write_i32(3, compressed_size)
    w.begin_struct(5)
    w.write_i32(1, num_values)
    w.write_i32(2, _PQ_PLAIN)
    w.write_i32(3, _PQ_RLE)
    w.write_i32(4, _PQ_RLE)
    w.end_struct()
    return w.finish()


def _write_parquet_pure_python(rows: Sequence[Mapping[str, Any]], path: Path) -> None:
    num_rows = len(rows)
    body = bytearray(_PARQUET_MAGIC)
    chunk_meta: list[tuple[str, int, int, int, int]] = []  # (col, pq_type, offset, uncomp_total, comp_total)
    total_uncompressed_rg = 0

    if num_rows > 0:
        for col_name, col_kind in PARQUET_COLUMNS:
            col_vals = [row.get(col_name) for row in rows]
            uncompressed_page, pq_type = _encode_plain_column(col_kind, col_vals)
            compressed_page = gzip.compress(uncompressed_page, compresslevel=6)
            page_hdr = _encode_page_header(num_rows, len(uncompressed_page), len(compressed_page))
            offset = len(body)
            body.extend(page_hdr)
            body.extend(compressed_page)
            uncomp_total = len(page_hdr) + len(uncompressed_page)
            comp_total = len(page_hdr) + len(compressed_page)
            total_uncompressed_rg += uncomp_total
            chunk_meta.append((col_name, pq_type, offset, uncomp_total, comp_total))

    w = _CompactWriter()
    w.write_i32(1, 1)  # Parquet format version 1
    w.write_list_header(2, _TC_STRUCT, 1 + len(PARQUET_COLUMNS))
    # Root schema element
    w.begin_list_elem_struct()
    w.write_str(4, "schema")
    w.write_i32(5, len(PARQUET_COLUMNS))
    w.end_struct()
    # Leaf schema elements
    kind_to_pq = {"string": _PQ_BYTE_ARRAY, "int64": _PQ_INT64, "double": _PQ_DOUBLE, "bool": _PQ_BOOLEAN}
    for col_name, col_kind in PARQUET_COLUMNS:
        w.begin_list_elem_struct()
        w.write_i32(1, kind_to_pq[col_kind])
        w.write_i32(3, _PQ_OPTIONAL)
        w.write_str(4, col_name)
        if col_kind == "string":
            w.write_i32(6, _PQ_UTF8)
        w.end_struct()

    w.write_i64(3, num_rows)
    w.write_list_header(4, _TC_STRUCT, 1 if num_rows > 0 else 0)
    if num_rows > 0:
        w.begin_list_elem_struct()
        w.write_list_header(1, _TC_STRUCT, len(chunk_meta))
        for col_name, pq_type, offset, uncomp_total, comp_total in chunk_meta:
            w.begin_list_elem_struct()
            w.write_i64(2, offset)
            w.begin_struct(3)
            w.write_i32(1, pq_type)
            w.write_i32_list(2, [_PQ_PLAIN, _PQ_RLE])
            w.write_str_list(3, [col_name])
            w.write_i32(4, _PQ_CODEC_GZIP)
            w.write_i64(5, num_rows)
            w.write_i64(6, uncomp_total)
            w.write_i64(7, comp_total)
            w.write_i64(9, offset)
            w.end_struct()
            w.end_struct()
        w.write_i64(2, total_uncompressed_rg)
        w.write_i64(3, num_rows)
        w.end_struct()

    w.write_list_header(5, _TC_STRUCT, 1)
    w.begin_list_elem_struct()
    w.write_str(1, "aristoteles.schema")
    w.write_str(2, TELEMETRY_SCHEMA_VERSION)
    w.end_struct()
    w.write_str(6, "techne-telemetry-parquet-v1")
    footer = w.finish()

    body.extend(footer)
    body.extend(struct.pack("<I", len(footer)))
    body.extend(_PARQUET_MAGIC)
    _atomic_write_0600(path, bytes(body))


def _read_parquet_pure_python(path: Path) -> list[dict[str, Any]]:
    raw = path.read_bytes()
    if len(raw) < 12 or raw[:4] != _PARQUET_MAGIC or raw[-4:] != _PARQUET_MAGIC:
        raise ValueError("invalid_parquet_magic")
    footer_len = struct.unpack_from("<I", raw, len(raw) - 8)[0]
    footer_start = len(raw) - 8 - footer_len
    if footer_start < 4:
        raise ValueError("invalid_parquet_footer_length")
    meta = _CompactReader(raw, footer_start).read_struct()
    num_rows = int(meta.get(3, 0))
    row_groups = meta.get(4, [])
    if num_rows == 0 or not row_groups:
        return []
    rows: list[dict[str, Any]] = []
    for rg in row_groups:
        rg_rows = int(rg[3])
        col_data: dict[str, list[Any]] = {}
        for chunk in rg[1]:
            cmeta = chunk[3]
            pq_type = int(cmeta[1])
            col_name = cmeta[3][0].decode("utf-8")
            codec = int(cmeta[4])
            data_offset = int(cmeta[9])
            page_reader = _CompactReader(raw, data_offset)
            page_hdr = page_reader.read_struct()
            compressed_size = int(page_hdr[3])
            page_num_values = int(page_hdr[5][1])
            comp_bytes = raw[page_reader.pos : page_reader.pos + compressed_size]
            if codec == _PQ_CODEC_UNCOMPRESSED:
                uncomp_bytes = comp_bytes
            elif codec == _PQ_CODEC_GZIP:
                uncomp_bytes = gzip.decompress(comp_bytes)
            else:
                raise ValueError(f"unsupported_parquet_codec:{codec}")
            col_data[col_name] = _decode_plain_column(pq_type, uncomp_bytes, page_num_values)
        for idx in range(rg_rows):
            rows.append({col: vals[idx] for col, vals in col_data.items()})
    return rows


def _atomic_write_0600(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _optional_module(name: str) -> Any | None:
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


def write_traces_parquet(spans: Sequence[TelemetrySpan | Mapping[str, Any]], path: Path) -> Path:
    """Write zero-content spans to ``traces.parquet`` with ``0600`` permissions.

    Uses ``pyarrow`` (zstd) when installed, else ``duckdb`` (zstd) when installed,
    else the built-in Apache Parquet v1 (gzip) writer.
    """
    rows = [s.to_row() if isinstance(s, TelemetrySpan) else dict(s) for s in spans]
    path.parent.mkdir(parents=True, exist_ok=True)
    pa = _optional_module("pyarrow")
    pq = _optional_module("pyarrow.parquet") if pa is not None else None
    if pa is not None and pq is not None:
        pa_types = {
            "string": pa.string(),
            "int64": pa.int64(),
            "double": pa.float64(),
            "bool": pa.bool_(),
        }
        schema = pa.schema([(name, pa_types[kind]) for name, kind in PARQUET_COLUMNS])
        columns = {name: [row.get(name) for row in rows] for name, _ in PARQUET_COLUMNS}
        table = pa.table(columns, schema=schema)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            os.chmod(tmp_path, 0o600)
            pq.write_table(table, tmp_path, compression="zstd")
            os.replace(tmp_path, path)
            os.chmod(path, 0o600)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise
        return path
    _write_parquet_pure_python(rows, path)
    return path


def read_traces_parquet(path: Path) -> list[dict[str, Any]]:
    """Read ``traces.parquet`` into typed row dicts (supports pyarrow, duckdb, or built-in Parquet v1)."""
    pa = _optional_module("pyarrow")
    pq = _optional_module("pyarrow.parquet") if pa is not None else None
    if pa is not None and pq is not None:
        return list(pq.read_table(path).to_pylist())
    return _read_parquet_pure_python(path)


# ---------------------------------------------------------------------------
# Flight Recorder & Custody-Aware OTLP/HTTP Exporter
# ---------------------------------------------------------------------------

def _default_otlp_sender(url: str, payload: dict[str, Any]) -> None:
    opener = build_opener(ProxyHandler({}))
    request = Request(
        url,
        json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        {"Content-Type": "application/json"},
        method="POST",
    )
    with opener.open(request, timeout=_EXPORT_TIMEOUT_S) as response:
        response.read(65536)


class TelemetryRecorder:
    """In-process ADR-0014 flight recorder + custody-gated OTLP/HTTP exporter."""

    def __init__(
        self,
        *,
        process_id: str = "",
        node_id: str = "",
        attempt_id: int | str = 1,
        profile: str = "",
        phase: str = "",
        custody_class: str = "public_reference",
        traces_path: Path | None = None,
        otlp_endpoint: str | None = None,
        otlp_sender: Callable[[str, dict[str, Any]], None] | None = None,
        root_context: W3CTraceContext | None = None,
        service_name: str = "techne",
    ) -> None:
        self.process_id = process_id
        self.node_id = node_id
        self.attempt_id: int | str = int(attempt_id) if isinstance(attempt_id, str) and attempt_id.isdigit() else attempt_id
        self.profile = profile
        self.phase = phase
        self.custody_class = validate_custody_class(custody_class)
        self.traces_path = traces_path
        if otlp_endpoint is None:
            env_ep = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
            self.otlp_endpoint: str | None = env_ep if env_ep.startswith(("http://", "https://")) else None
        else:
            self.otlp_endpoint = otlp_endpoint.strip() or None
        self.otlp_sender = otlp_sender or _default_otlp_sender
        self.service_name = service_name
        inherited = current_trace_context()
        if root_context is not None:
            self.root_context = root_context
        elif inherited is not None:
            self.root_context = inherited.child()
        else:
            self.root_context = W3CTraceContext.new_root()
        self.spans: list[TelemetrySpan] = []
        self._exported_ids: set[str] = set()
        self.blocked_remote_exports: int = 0
        self.remote_exports_sent: int = 0
        self.last_mcp_span: TelemetrySpan | None = None

    def _base_attributes(self, custody_class: str | None = None) -> dict[str, Any]:
        attrs: dict[str, Any] = {"aristoteles.custody.class": validate_custody_class(custody_class or self.custody_class)}
        if self.process_id:
            attrs["aristoteles.praxis.process_id"] = self.process_id
        if self.node_id:
            attrs["aristoteles.praxis.node_id"] = self.node_id
        attrs["aristoteles.praxis.attempt_id"] = self.attempt_id
        if self.profile:
            attrs["aristoteles.techne.profile"] = self.profile
        if self.phase:
            attrs["aristoteles.techne.phase"] = self.phase
        return attrs

    def start_span(
        self,
        name: str,
        *,
        kind: str = "INTERNAL",
        parent: W3CTraceContext | None = None,
        attributes: Mapping[str, Any] | None = None,
        custody_class: str | None = None,
    ) -> TelemetrySpan:
        parent_ctx = parent or current_trace_context() or self.root_context
        child_ctx = parent_ctx.child()
        merged = self._base_attributes(custody_class)
        if attributes:
            merged.update(attributes)
        return TelemetrySpan(
            name=name,
            kind=kind,
            context=child_ctx,
            parent_span_id=parent_ctx.span_id,
            attributes=merged,
        )

    @contextmanager
    def span(
        self,
        name: str,
        *,
        kind: str = "INTERNAL",
        parent: W3CTraceContext | None = None,
        attributes: Mapping[str, Any] | None = None,
        custody_class: str | None = None,
    ) -> Iterator[TelemetrySpan]:
        active = self.start_span(name, kind=kind, parent=parent, attributes=attributes, custody_class=custody_class)
        with trace_context_scope(active.context):
            try:
                yield active
            except BaseException:
                active.status = "ERROR"
                raise
            finally:
                active.finish()
                self.spans.append(active)

    def record_llm_turn(
        self,
        *,
        system: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cache_read_input_tokens: int = 0,
        finish_reasons: Sequence[str] = ("stop",),
        prefix_cache_hit: bool = True,
        scrubber_redactions: int = 0,
        turn: int | None = None,
        phase: str | None = None,
        cost_usd: float | None = None,
        prompt_sha256: str | None = None,
        completion_sha256: str | None = None,
        artifact_sha256: str | None = None,
        input_bytes: int | None = None,
        output_bytes: int | None = None,
        custody_class: str | None = None,
        parent: W3CTraceContext | None = None,
        start_time_unix_nano: int | None = None,
        end_time_unix_nano: int | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> TelemetrySpan:
        attrs: dict[str, Any] = {
            **(extra or {}),
            "gen_ai.system": system,
            "gen_ai.request.model": model,
            "gen_ai.usage.input_tokens": int(input_tokens),
            "gen_ai.usage.output_tokens": int(output_tokens),
            "gen_ai.usage.cache_read_input_tokens": int(cache_read_input_tokens),
            "gen_ai.response.finish_reasons": list(finish_reasons),
            "aristoteles.techne.prefix_cache_hit": bool(prefix_cache_hit),
            "aristoteles.techne.scrubber_redactions": int(scrubber_redactions),
        }
        if turn is not None:
            attrs["aristoteles.techne.turn"] = int(turn)
        if phase is not None:
            attrs["aristoteles.techne.phase"] = phase
        if cost_usd is not None:
            attrs["aristoteles.techne.cost_usd"] = float(cost_usd)
        if prompt_sha256 is not None:
            attrs["aristoteles.techne.prompt_sha256"] = prompt_sha256
        if completion_sha256 is not None:
            attrs["aristoteles.techne.completion_sha256"] = completion_sha256
        if artifact_sha256 is not None:
            attrs["aristoteles.artifact.sha256"] = artifact_sha256
        if input_bytes is not None:
            attrs["aristoteles.techne.input_bytes"] = int(input_bytes)
        if output_bytes is not None:
            attrs["aristoteles.techne.output_bytes"] = int(output_bytes)
        span = self.start_span("gen_ai.chat", kind="CLIENT", parent=parent, attributes=attrs, custody_class=custody_class)
        if start_time_unix_nano is not None:
            span.start_time_unix_nano = start_time_unix_nano
        span.finish(end_time_unix_nano)
        self.spans.append(span)
        return span

    def record_mcp_call(
        self,
        *,
        tool_name: str,
        outcome: str,
        arguments_sha256: str,
        method: str = "tools/call",
        artifact_sha256: str | None = None,
        artifact_uri: str | None = None,
        spill_bytes: int = 0,
        scrubber_redactions: int = 0,
        flock_wait_ms: int | None = None,
        phase: str | None = None,
        custody_class: str | None = None,
        parent: W3CTraceContext | None = None,
        context: W3CTraceContext | None = None,
        extra_attributes: Mapping[str, Any] | None = None,
        start_time_unix_nano: int | None = None,
        end_time_unix_nano: int | None = None,
    ) -> TelemetrySpan:
        attrs: dict[str, Any] = {
            "mcp.method.name": method,
            "aristoteles.tool.name": tool_name,
            "mcp.tool.outcome": outcome,
            "aristoteles.tool.arguments_sha256": arguments_sha256,
            "aristoteles.techne.spill_bytes": int(spill_bytes),
            "aristoteles.techne.scrubber_redactions": int(scrubber_redactions),
        }
        if artifact_sha256 is not None:
            attrs["aristoteles.artifact.sha256"] = artifact_sha256
        if artifact_uri is not None:
            attrs["aristoteles.artifact.uri"] = artifact_uri
        if flock_wait_ms is not None:
            attrs["aristoteles.oikos.flock_wait_ms"] = int(flock_wait_ms)
        if phase is not None:
            attrs["aristoteles.techne.phase"] = phase
        if extra_attributes:
            attrs.update(extra_attributes)
        span_name = f"{method} {tool_name}"
        if context is not None:
            parent_ctx = parent or current_trace_context() or self.root_context
            merged = self._base_attributes(custody_class)
            merged.update(attrs)
            span = TelemetrySpan(
                name=span_name,
                kind="CLIENT",
                context=context,
                parent_span_id=parent_ctx.span_id,
                attributes=merged,
            )
        else:
            span = self.start_span(span_name, kind="CLIENT", parent=parent, attributes=attrs, custody_class=custody_class)
        if start_time_unix_nano is not None:
            span.start_time_unix_nano = start_time_unix_nano
        span.finish(end_time_unix_nano)
        self.spans.append(span)
        self.last_mcp_span = span
        return span

    def record_circuit_breaker_anomaly(
        self,
        *,
        reason_code: str,
        streak_count: int,
        turn: int | None = None,
        phase: str | None = None,
        event_digest_sha256: str | None = None,
        custody_class: str | None = None,
        parent: W3CTraceContext | None = None,
    ) -> TelemetrySpan:
        """Record a zero-content ADR-0014 trajectory circuit-breaker anomaly span."""
        attrs: dict[str, Any] = {
            "aristoteles.techne.circuit_breaker_tripped": True,
            "aristoteles.techne.circuit_breaker_reason_code": reason_code,
            "aristoteles.techne.circuit_breaker_streak_count": int(streak_count),
        }
        if turn is not None:
            attrs["aristoteles.techne.turn"] = int(turn)
        if phase is not None:
            attrs["aristoteles.techne.phase"] = phase
        if event_digest_sha256 is not None:
            attrs["aristoteles.artifact.sha256"] = event_digest_sha256
        span = self.start_span(
            "aristoteles.techne.trajectory_anomaly",
            kind="INTERNAL",
            parent=parent,
            attributes=attrs,
            custody_class=custody_class,
        )
        span.status = "ERROR"
        span.status_message = reason_code
        span.finish()
        self.spans.append(span)
        return span

    def export_otlp(self) -> int:
        """Forward only non-restricted spans to ``OTEL_EXPORTER_OTLP_ENDPOINT`` (OBS-INV-02)."""
        pending = [s for s in self.spans if s.context.span_id not in self._exported_ids]
        if not pending:
            return 0
        allowed: list[TelemetrySpan] = []
        for span in pending:
            if is_restricted_custody(span.custody_class):
                self.blocked_remote_exports += 1
                self._exported_ids.add(span.context.span_id)
            else:
                allowed.append(span)
        if not allowed or not self.otlp_endpoint:
            return 0
        url = self.otlp_endpoint.rstrip("/") + "/v1/traces"
        body = {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": self.service_name}},
                        ]
                    },
                    "scopeSpans": [
                        {
                            "scope": {"name": "techne.harness.telemetry", "version": TELEMETRY_SCHEMA_VERSION},
                            "spans": [span.to_otlp() for span in allowed],
                        }
                    ],
                }
            ]
        }
        self.otlp_sender(url, body)
        for span in allowed:
            self._exported_ids.add(span.context.span_id)
        self.remote_exports_sent += len(allowed)
        return len(allowed)

    def flush(self, path: Path | None = None, *, export_remote: bool = True) -> Path:
        """Flush all spans to local ``traces.parquet`` (``0600``) and export non-restricted spans via OTLP."""
        target = path or self.traces_path
        if target is None:
            raise ValueError("traces_path_required")
        write_traces_parquet(self.spans, target)
        if export_remote:
            with contextlib.suppress(Exception):
                self.export_otlp()
        return target

    def scorecard(
        self,
        *,
        require_verification_for_synthesis: bool = True,
        cache_hit_threshold: float = 0.85,
        duplicate_failure_threshold: int = 2,
    ) -> TrajectoryScorecard:
        return evaluate_trajectory(
            self.spans,
            require_verification_for_synthesis=require_verification_for_synthesis,
            cache_hit_threshold=cache_hit_threshold,
            duplicate_failure_threshold=duplicate_failure_threshold,
        )


# ---------------------------------------------------------------------------
# Deterministic Trajectory Scorecard & CI Gates (ADR-0014 §5)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TrajectoryScorecard:
    schema: str
    process_id: str
    profile: str
    total_turns: int
    total_cost_usd: float
    wall_seconds: float
    heavy_flock_wait_seconds: float
    prefix_cache_hit_ratio: float
    mcp_calls_total: int
    mcp_tool_errors: int
    mcp_abstain_calls: int
    mcp_protocol_errors: int
    duplicate_failing_calls: int
    scrubber_redactions: int
    total_spill_bytes: int
    verification_present: bool
    synthesis_present: bool
    gate_failures: tuple[str, ...]
    verdict: str
    otlp_schema_violation_count: int = 0
    circuit_breaker_trips: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "process_id": self.process_id,
            "profile": self.profile,
            "total_turns": self.total_turns,
            "total_cost_usd": round(self.total_cost_usd, 6),
            "wall_seconds": round(self.wall_seconds, 4),
            "heavy_flock_wait_seconds": round(self.heavy_flock_wait_seconds, 4),
            "prefix_cache_hit_ratio": round(self.prefix_cache_hit_ratio, 4),
            "mcp_calls_total": self.mcp_calls_total,
            "mcp_tool_errors": self.mcp_tool_errors,
            "mcp_abstain_calls": self.mcp_abstain_calls,
            "mcp_protocol_errors": self.mcp_protocol_errors,
            "duplicate_failing_calls": self.duplicate_failing_calls,
            "scrubber_redactions": self.scrubber_redactions,
            "total_spill_bytes": self.total_spill_bytes,
            "otlp_schema_violation_count": self.otlp_schema_violation_count,
            "circuit_breaker_trips": self.circuit_breaker_trips,
            "verification_present": self.verification_present,
            "synthesis_present": self.synthesis_present,
            "gate_failures": list(self.gate_failures),
            "verdict": self.verdict,
        }


def _row_attrs(row: Mapping[str, Any]) -> dict[str, Any]:
    raw = row.get("attributes_json")
    if isinstance(raw, str) and raw:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    return {}


def evaluate_trajectory(
    spans: Sequence[TelemetrySpan | Mapping[str, Any]],
    *,
    require_verification_for_synthesis: bool = True,
    cache_hit_threshold: float = 0.85,
    duplicate_failure_threshold: int = 2,
) -> TrajectoryScorecard:
    """Evaluate a recorded span sequence (or decoded ``traces.parquet`` rows) against ADR-0014 §5 gates."""
    rows = [s.to_row() if isinstance(s, TelemetrySpan) else dict(s) for s in spans]
    process_id = ""
    profile = ""
    total_turns = 0
    total_cost_usd = 0.0
    total_input_tokens = 0
    total_cache_read_tokens = 0
    guard_hits = 0
    guard_total = 0
    mcp_calls_total = 0
    mcp_tool_errors = 0
    mcp_abstain_calls = 0
    mcp_protocol_errors = 0
    scrubber_redactions = 0
    total_spill_bytes = 0
    flock_wait_ms = 0
    otlp_schema_violation_count = 0
    circuit_breaker_trips = 0
    start_ns_min: int | None = None
    end_ns_max: int | None = None
    schema_ok = True
    verification_present = False
    synthesis_present = False

    # Track consecutive/unrecovered failing calls per (tool_name, arguments_sha256) since last state change.
    failing_streak: dict[tuple[str, str], int] = {}
    duplicate_failing_calls = 0

    for row in rows:
        attrs = _row_attrs(row)
        trace_id = str(row.get("trace_id") or "")
        span_id = str(row.get("span_id") or "")
        traceparent = str(row.get("traceparent") or "")
        custody = str(row.get("aristoteles_custody_class") or "")
        if (
            W3CTraceContext.parse_traceparent(traceparent) is None
            or len(trace_id) != 32
            or len(span_id) != 16
            or custody not in VALID_CUSTODY_CLASSES
        ):
            schema_ok = False
        if any(k in FORBIDDEN_CONTENT_KEYS or k not in CANONICAL_ATTRIBUTE_KEYS for k in attrs):
            schema_ok = False

        if not process_id and row.get("aristoteles_praxis_process_id"):
            process_id = str(row["aristoteles_praxis_process_id"])
        if not profile and row.get("aristoteles_techne_profile"):
            profile = str(row["aristoteles_techne_profile"])

        s_ns = row.get("start_time_unix_nano")
        e_ns = row.get("end_time_unix_nano")
        if isinstance(s_ns, int):
            start_ns_min = s_ns if start_ns_min is None else min(start_ns_min, s_ns)
        if isinstance(e_ns, int):
            end_ns_max = e_ns if end_ns_max is None else max(end_ns_max, e_ns)

        redactions = int(row.get("aristoteles_techne_scrubber_redactions") or 0)
        scrubber_redactions += redactions
        if redactions > 0 and row.get("status") != "ERROR":
            schema_ok = False

        total_spill_bytes += int(row.get("aristoteles_techne_spill_bytes") or 0)
        raw_flock = row.get("aristoteles_oikos_flock_wait_ms")
        heavy_flock = attrs.get("aristoteles.oikos.heavy_solver_flock_wait_ms")
        laplace_flock = attrs.get("aristoteles.laplace.heavy_flock_wait_ms")
        if raw_flock is not None:
            flock_wait_ms += int(raw_flock)
        elif isinstance(heavy_flock, int) and not isinstance(heavy_flock, bool):
            flock_wait_ms += heavy_flock
        elif isinstance(laplace_flock, int) and not isinstance(laplace_flock, bool):
            flock_wait_ms += laplace_flock
        raw_violations = attrs.get("aristoteles.oikos.otlp_schema_violation_count")
        if isinstance(raw_violations, int) and not isinstance(raw_violations, bool) and raw_violations > 0:
            otlp_schema_violation_count += raw_violations
        if attrs.get("aristoteles.techne.circuit_breaker_tripped") is True:
            circuit_breaker_trips += 1
        if isinstance(attrs.get("aristoteles.techne.cost_usd"), (int, float)):
            total_cost_usd += float(attrs["aristoteles.techne.cost_usd"])

        name = str(row.get("name") or "")
        phase = str(row.get("aristoteles_techne_phase") or "")
        if row.get("gen_ai_request_model") is not None or name == "gen_ai.chat":
            total_turns += 1
            in_tok = int(row.get("gen_ai_usage_input_tokens") or 0)
            cache_tok = int(row.get("gen_ai_usage_cache_read_input_tokens") or 0)
            total_input_tokens += in_tok
            total_cache_read_tokens += cache_tok
            hit = row.get("aristoteles_techne_prefix_cache_hit")
            if isinstance(hit, bool):
                guard_total += 1
                if hit:
                    guard_hits += 1
            if phase == "synthesize":
                synthesis_present = True

        outcome = row.get("mcp_tool_outcome")
        if outcome is not None:
            mcp_calls_total += 1
            tool_name = str(attrs.get("aristoteles.tool.name") or name.split(" ", 1)[-1])
            args_sha = str(row.get("aristoteles_tool_arguments_sha256") or "")
            if outcome == "ok":
                failing_streak.clear()
                if tool_name in VERIFICATION_TOOLS:
                    verification_present = True
            elif outcome == "abstain":
                mcp_abstain_calls += 1
            elif outcome in ("tool_error", "protocol_error"):
                if outcome == "tool_error":
                    mcp_tool_errors += 1
                else:
                    mcp_protocol_errors += 1
                key = (tool_name, args_sha)
                prev = failing_streak.get(key, 0)
                failing_streak[key] = prev + 1
                if failing_streak[key] == 2:
                    duplicate_failing_calls += 2
                elif failing_streak[key] > 2:
                    duplicate_failing_calls += 1
            else:
                schema_ok = False
        elif name in ("tool/stage_effect", "tools/call stage_effect", "commit", "synthesize"):
            synthesis_present = True

    wall_seconds = (
        max((end_ns_max - start_ns_min) / 1_000_000_000.0, 0.0)
        if start_ns_min is not None and end_ns_max is not None
        else 0.0
    )

    prompt_total = total_input_tokens + total_cache_read_tokens
    token_ratio = (total_cache_read_tokens / prompt_total) if prompt_total > 0 else None
    guard_ratio = (guard_hits / guard_total) if guard_total > 0 else None
    if token_ratio is not None and guard_ratio is not None:
        prefix_cache_hit_ratio = min(token_ratio, guard_ratio)
    elif token_ratio is not None:
        prefix_cache_hit_ratio = token_ratio
    elif guard_ratio is not None:
        prefix_cache_hit_ratio = guard_ratio
    else:
        prefix_cache_hit_ratio = 1.0

    failures: list[str] = []
    if total_turns >= 2 and prefix_cache_hit_ratio < cache_hit_threshold:
        failures.append("prefix_cache_integrity")
    if duplicate_failing_calls >= duplicate_failure_threshold:
        failures.append("retry_loop_thrashing")
    if require_verification_for_synthesis and synthesis_present and not verification_present:
        failures.append("mandatory_verification_gate")
    if scrubber_redactions > 0:
        failures.append("scrubber_redaction_alert")
    if otlp_schema_violation_count > 0:
        failures.append("otlp_schema_violation")
    if circuit_breaker_trips > 0:
        failures.append("circuit_breaker_tripped")
    if not schema_ok:
        failures.append("schema_conformance")

    return TrajectoryScorecard(
        schema=SCORECARD_SCHEMA,
        process_id=process_id,
        profile=profile,
        total_turns=total_turns,
        total_cost_usd=total_cost_usd,
        wall_seconds=wall_seconds,
        heavy_flock_wait_seconds=flock_wait_ms / 1000.0,
        prefix_cache_hit_ratio=prefix_cache_hit_ratio,
        mcp_calls_total=mcp_calls_total,
        mcp_tool_errors=mcp_tool_errors,
        mcp_abstain_calls=mcp_abstain_calls,
        mcp_protocol_errors=mcp_protocol_errors,
        duplicate_failing_calls=duplicate_failing_calls,
        scrubber_redactions=scrubber_redactions,
        total_spill_bytes=total_spill_bytes,
        verification_present=verification_present,
        synthesis_present=synthesis_present,
        gate_failures=tuple(failures),
        verdict="PASS" if not failures else "FAIL",
        otlp_schema_violation_count=otlp_schema_violation_count,
        circuit_breaker_trips=circuit_breaker_trips,
    )
