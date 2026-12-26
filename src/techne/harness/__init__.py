"""Techne harness observability, W3C trace propagation, trajectory evaluation (ADR-0014),
native Chora C++17 simulation exports (ADR-0017 / TECHNE-130), spill-safe Logos MCP
adapter exports (ADR-0021 / LOGOS-237), and spill-safe Laplace MCP adapter exports
(ADR-0022 / LAPLACE-312)."""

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
    VALID_CIRCUIT_BREAKER_REASONS,
    VALID_CUSTODY_CLASSES,
    VALID_LAPLACE_LANES,
    VALID_LAPLACE_OUTCOMES,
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
    from techne.harness.benchmark_25 import (
        BENCHMARK_25_CASES,
        BENCHMARK_25_SCHEMA,
        REQUIRED_LANGUAGES,
        Benchmark25Report,
        BenchmarkCaseResult,
        BenchmarkCaseSpec,
        run_benchmark_25,
    )
    from techne.harness.circuit_breaker import (
        ANOMALY_SCHEMA,
        REASON_COMPILE_FAIL_SPIRAL,
        REASON_CPG_SLICE_CURSOR_LOOP,
        REASON_INVARIANT_REPAIR_BLIND_RETRY,
        CircuitBreakerTrippedError,
        TrajectoryAnomalyRecord,
        TrajectoryCircuitBreaker,
        evaluate_trajectory_circuit_breakers,
    )
    from techne.harness.laplace import (
        DEFAULT_LAPLACE_ENDPOINT,
        LAPLACE_RECEIPT_SCHEMA,
        LAPLACE_SCHEDULE_SCHEMA,
        LAPLACE_SLICE_SCHEMA,
        LAPLACE_TOOL_REGISTRY,
        LAPLACE_TOOL_SCHEMAS,
        LAPLACE_TRANSCRIPT_SCHEMA,
        LaplaceMcpAdapter,
        build_laplace_mcp_server,
        classify_laplace_lane,
        contain_laplace_output,
        sanitize_untrusted_target_code,
    )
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

_LAPLACE_EXPORTS: frozenset[str] = frozenset({
    "DEFAULT_LAPLACE_ENDPOINT",
    "LAPLACE_RECEIPT_SCHEMA",
    "LAPLACE_SCHEDULE_SCHEMA",
    "LAPLACE_SLICE_SCHEMA",
    "LAPLACE_TOOL_REGISTRY",
    "LAPLACE_TOOL_SCHEMAS",
    "LAPLACE_TRANSCRIPT_SCHEMA",
    "LaplaceMcpAdapter",
    "build_laplace_mcp_server",
    "classify_laplace_lane",
    "contain_laplace_output",
    "sanitize_untrusted_target_code",
})

_CIRCUIT_BREAKER_EXPORTS: frozenset[str] = frozenset({
    "ANOMALY_SCHEMA",
    "REASON_COMPILE_FAIL_SPIRAL",
    "REASON_CPG_SLICE_CURSOR_LOOP",
    "REASON_INVARIANT_REPAIR_BLIND_RETRY",
    "CircuitBreakerTrippedError",
    "TrajectoryAnomalyRecord",
    "TrajectoryCircuitBreaker",
    "evaluate_trajectory_circuit_breakers",
})

_BENCHMARK_25_EXPORTS: frozenset[str] = frozenset({
    "BENCHMARK_25_CASES",
    "BENCHMARK_25_SCHEMA",
    "REQUIRED_LANGUAGES",
    "Benchmark25Report",
    "BenchmarkCaseResult",
    "BenchmarkCaseSpec",
    "run_benchmark_25",
})

__all__ = [
    "ANOMALY_SCHEMA",
    "BENCHMARK_25_CASES",
    "BENCHMARK_25_SCHEMA",
    "CANONICAL_ATTRIBUTE_KEYS",
    "CHORA_TOOL_REGISTRY",
    "CHORA_TOOL_SCHEMAS",
    "DEFAULT_CHORA_ENDPOINT",
    "DEFAULT_LAPLACE_ENDPOINT",
    "DEFAULT_LOGOS_ENDPOINT",
    "FORBIDDEN_CONTENT_KEYS",
    "LAPLACE_RECEIPT_SCHEMA",
    "LAPLACE_SCHEDULE_SCHEMA",
    "LAPLACE_SLICE_SCHEMA",
    "LAPLACE_TOOL_REGISTRY",
    "LAPLACE_TOOL_SCHEMAS",
    "LAPLACE_TRANSCRIPT_SCHEMA",
    "LOGOS_ARCH_VERDICT_SCHEMA",
    "LOGOS_ENVELOPE_SCHEMA",
    "LOGOS_RECEIPT_SCHEMA",
    "LOGOS_TOOL_REGISTRY",
    "LOGOS_TOOL_SCHEMAS",
    "LOGOS_WITNESS_SCHEMA",
    "REASON_COMPILE_FAIL_SPIRAL",
    "REASON_CPG_SLICE_CURSOR_LOOP",
    "REASON_INVARIANT_REPAIR_BLIND_RETRY",
    "REQUIRED_LANGUAGES",
    "RESTRICTED_CUSTODY_CLASSES",
    "SCORECARD_SCHEMA",
    "STANDARD_LEAN_AXIOMS",
    "TELEMETRY_SCHEMA_VERSION",
    "VALID_CHORA_LANES",
    "VALID_CHORA_STATUSES",
    "VALID_CIRCUIT_BREAKER_REASONS",
    "VALID_CUSTODY_CLASSES",
    "VALID_LAPLACE_LANES",
    "VALID_LAPLACE_OUTCOMES",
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
    "Benchmark25Report",
    "BenchmarkCaseResult",
    "BenchmarkCaseSpec",
    "ChoraSimAdapter",
    "CircuitBreakerTrippedError",
    "LaplaceMcpAdapter",
    "LogosMcpAdapter",
    "TelemetryInvariantError",
    "TelemetryRecorder",
    "TelemetrySpan",
    "TrajectoryAnomalyRecord",
    "TrajectoryCircuitBreaker",
    "TrajectoryScorecard",
    "W3CTraceContext",
    "build_chora_mcp_server",
    "build_laplace_mcp_server",
    "build_logos_mcp_server",
    "classify_laplace_lane",
    "classify_mcp_outcome",
    "contain_laplace_output",
    "current_trace_context",
    "evaluate_trajectory",
    "evaluate_trajectory_circuit_breakers",
    "extract_mcp_meta",
    "inject_mcp_meta",
    "is_restricted_custody",
    "read_traces_parquet",
    "run_benchmark_25",
    "sanitize_untrusted_target_code",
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
    if name in _LAPLACE_EXPORTS:
        from techne.harness import laplace as _laplace

        return getattr(_laplace, name)
    if name in _CIRCUIT_BREAKER_EXPORTS:
        from techne.harness import circuit_breaker as _cb

        return getattr(_cb, name)
    if name in _BENCHMARK_25_EXPORTS:
        from techne.harness import benchmark_25 as _b25

        return getattr(_b25, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
