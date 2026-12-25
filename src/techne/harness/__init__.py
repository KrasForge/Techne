"""Techne harness observability, W3C trace propagation, trajectory evaluation (ADR-0014),
and native Chora C++17 simulation exports (ADR-0017 / TECHNE-130)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from techne.harness.telemetry import (
    CANONICAL_ATTRIBUTE_KEYS,
    FORBIDDEN_CONTENT_KEYS,
    RESTRICTED_CUSTODY_CLASSES,
    SCORECARD_SCHEMA,
    TELEMETRY_SCHEMA_VERSION,
    VALID_CHORA_LANES,
    VALID_CHORA_STATUSES,
    VALID_CUSTODY_CLASSES,
    VALID_MCP_OUTCOMES,
    VALID_MEV_ARCHETYPES,
    VALID_MEV_GATE_STATUSES,
    VALID_MEV_STAGES,
    VALID_MORPHE_CUSTODY_MODES,
    VALID_MORPHE_STAGES,
    VALID_OIKOS_SLICES,
    VERIFICATION_TOOLS,
    TelemetryInvariantError,
    TelemetryRecorder,
    TelemetrySpan,
    TrajectoryScorecard,
    W3CTraceContext,
    classify_mcp_outcome,
    current_trace_context,
    evaluate_trajectory,
    extract_mcp_meta,
    inject_mcp_meta,
    is_restricted_custody,
    read_traces_parquet,
    scrub_span_attributes,
    sha256_hex,
    trace_context_scope,
    validate_attribute,
    write_traces_parquet,
)

if TYPE_CHECKING:
    from techne.harness.sim import (
        CHORA_TOOL_REGISTRY,
        CHORA_TOOL_SCHEMAS,
        DEFAULT_CHORA_ENDPOINT,
        ChoraSimAdapter,
        build_chora_mcp_server,
    )

_SIM_EXPORTS: frozenset[str] = frozenset({
    "CHORA_TOOL_REGISTRY",
    "CHORA_TOOL_SCHEMAS",
    "DEFAULT_CHORA_ENDPOINT",
    "ChoraSimAdapter",
    "build_chora_mcp_server",
})

__all__ = [
    "CANONICAL_ATTRIBUTE_KEYS",
    "CHORA_TOOL_REGISTRY",
    "CHORA_TOOL_SCHEMAS",
    "DEFAULT_CHORA_ENDPOINT",
    "FORBIDDEN_CONTENT_KEYS",
    "RESTRICTED_CUSTODY_CLASSES",
    "SCORECARD_SCHEMA",
    "TELEMETRY_SCHEMA_VERSION",
    "VALID_CHORA_LANES",
    "VALID_CHORA_STATUSES",
    "VALID_CUSTODY_CLASSES",
    "VALID_MCP_OUTCOMES",
    "VALID_MEV_ARCHETYPES",
    "VALID_MEV_GATE_STATUSES",
    "VALID_MEV_STAGES",
    "VALID_MORPHE_CUSTODY_MODES",
    "VALID_MORPHE_STAGES",
    "VALID_OIKOS_SLICES",
    "VERIFICATION_TOOLS",
    "ChoraSimAdapter",
    "TelemetryInvariantError",
    "TelemetryRecorder",
    "TelemetrySpan",
    "TrajectoryScorecard",
    "W3CTraceContext",
    "build_chora_mcp_server",
    "classify_mcp_outcome",
    "current_trace_context",
    "evaluate_trajectory",
    "extract_mcp_meta",
    "inject_mcp_meta",
    "is_restricted_custody",
    "read_traces_parquet",
    "scrub_span_attributes",
    "sha256_hex",
    "trace_context_scope",
    "validate_attribute",
    "write_traces_parquet",
]


def __getattr__(name: str) -> Any:
    if name in _SIM_EXPORTS:
        from techne.harness import sim as _sim

        return getattr(_sim, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
