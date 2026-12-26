"""Techne harness observability, W3C trace propagation, trajectory evaluation (ADR-0014),
native Chora C++17 simulation exports (ADR-0017 / TECHNE-130), and spill-safe Logos MCP
adapter exports (ADR-0021 / LOGOS-237)."""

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
    VALID_LOGOS_LANES,
    VALID_LOGOS_PLANES,
    VALID_LOGOS_VERDICTS,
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
    from techne.harness.logos import (
        DEFAULT_LOGOS_ENDPOINT,
        LOGOS_ARCH_VERDICT_SCHEMA,
        LOGOS_ENVELOPE_SCHEMA,
        LOGOS_RECEIPT_SCHEMA,
        LOGOS_TOOL_REGISTRY,
        LOGOS_TOOL_SCHEMAS,
        LOGOS_WITNESS_SCHEMA,
        STANDARD_LEAN_AXIOMS,
        LogosMcpAdapter,
        build_logos_mcp_server,
    )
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

_LOGOS_EXPORTS: frozenset[str] = frozenset({
    "DEFAULT_LOGOS_ENDPOINT",
    "LOGOS_ARCH_VERDICT_SCHEMA",
    "LOGOS_ENVELOPE_SCHEMA",
    "LOGOS_RECEIPT_SCHEMA",
    "LOGOS_TOOL_REGISTRY",
    "LOGOS_TOOL_SCHEMAS",
    "LOGOS_WITNESS_SCHEMA",
    "STANDARD_LEAN_AXIOMS",
    "LogosMcpAdapter",
    "build_logos_mcp_server",
})

__all__ = [
    "CANONICAL_ATTRIBUTE_KEYS",
    "CHORA_TOOL_REGISTRY",
    "CHORA_TOOL_SCHEMAS",
    "DEFAULT_CHORA_ENDPOINT",
    "DEFAULT_LOGOS_ENDPOINT",
    "FORBIDDEN_CONTENT_KEYS",
    "LOGOS_ARCH_VERDICT_SCHEMA",
    "LOGOS_ENVELOPE_SCHEMA",
    "LOGOS_RECEIPT_SCHEMA",
    "LOGOS_TOOL_REGISTRY",
    "LOGOS_TOOL_SCHEMAS",
    "LOGOS_WITNESS_SCHEMA",
    "RESTRICTED_CUSTODY_CLASSES",
    "SCORECARD_SCHEMA",
    "STANDARD_LEAN_AXIOMS",
    "TELEMETRY_SCHEMA_VERSION",
    "VALID_CHORA_LANES",
    "VALID_CHORA_STATUSES",
    "VALID_CUSTODY_CLASSES",
    "VALID_LOGOS_LANES",
    "VALID_LOGOS_PLANES",
    "VALID_LOGOS_VERDICTS",
    "VALID_MCP_OUTCOMES",
    "VALID_MEV_ARCHETYPES",
    "VALID_MEV_GATE_STATUSES",
    "VALID_MEV_STAGES",
    "VALID_MORPHE_CUSTODY_MODES",
    "VALID_MORPHE_STAGES",
    "VALID_OIKOS_SLICES",
    "VERIFICATION_TOOLS",
    "ChoraSimAdapter",
    "LogosMcpAdapter",
    "TelemetryInvariantError",
    "TelemetryRecorder",
    "TelemetrySpan",
    "TrajectoryScorecard",
    "W3CTraceContext",
    "build_chora_mcp_server",
    "build_logos_mcp_server",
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
    if name in _LOGOS_EXPORTS:
        from techne.harness import logos as _logos

        return getattr(_logos, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
