"""`praxis-eval` Trajectory Circuit Breakers (`TECHNE-125`, ADR-0014 / `SAB-TECHNE-03`).

Evaluates live trajectory events and ADR-0014 spans to halt runaway agent loops early
when deterministic budgets breach:
1. ``compile_fail_streak > 3`` without calling ``type_and_trait_bounds`` or
   ``macro_and_layout_expand`` (``SAB-TECHNE-03`` -> ``compile_fail_spiral``).
2. Repeated identical ``cpg_slice`` cursors (``repeat_threshold >= 3`` ->
   ``cpg_slice_cursor_loop``).
3. ``2`` failed ``prepare_invariant_repairs`` retries without calling
   ``coverage_blocker_diagnose`` (``invariant_repair_blind_retry``).

Emits a structured zero-content ADR-0014 trajectory anomaly record containing strictly
``circuit_breaker_tripped``, ``reason_code``, ``streak_count``, and SHA-256 event digests
(zero raw source code, prompts, or tool outputs).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from techne.harness.telemetry import (
    VALID_CIRCUIT_BREAKER_REASONS,
    TelemetryRecorder,
    TelemetrySpan,
    sha256_hex,
)

ANOMALY_SCHEMA = "aristoteles.trajectory-anomaly-v1"

REASON_COMPILE_FAIL_SPIRAL = "compile_fail_spiral"
REASON_CPG_SLICE_CURSOR_LOOP = "cpg_slice_cursor_loop"
REASON_INVARIANT_REPAIR_BLIND_RETRY = "invariant_repair_blind_retry"

DEFAULT_MAX_COMPILE_FAIL_STREAK = 3  # trips on streak > 3 (4th consecutive failing edit)
DEFAULT_CPG_SLICE_REPEAT_THRESHOLD = 3
DEFAULT_INVARIANT_REPAIR_FAIL_THRESHOLD = 2

_DIAGNOSTIC_INSPECTION_TOOLS: frozenset[str] = frozenset({
    "type_and_trait_bounds",
    "macro_and_layout_expand",
})
_CPG_SLICE_TOOLS: frozenset[str] = frozenset({"cpg_slice"})
_INVARIANT_REPAIR_TOOLS: frozenset[str] = frozenset({"prepare_invariant_repairs"})
_COVERAGE_DIAGNOSE_TOOLS: frozenset[str] = frozenset({"coverage_blocker_diagnose"})
_COMPILE_CHECK_TOOLS: frozenset[str] = frozenset({"diagnostics_delta", "compile", "workspace_exec"})


def _short_tool(tool_name: str) -> str:
    clean = tool_name.strip()
    if " " in clean:
        clean = clean.split(" ")[-1]
    if "/" in clean:
        clean = clean.split("/", 1)[1]
    return clean


@dataclass(frozen=True)
class TrajectoryAnomalyRecord:
    """Zero-content ADR-0014 trajectory anomaly emitted when a circuit breaker trips."""

    schema: str
    circuit_breaker_tripped: bool
    reason_code: str
    streak_count: int
    threshold: int
    turn: int
    remediation_tools: tuple[str, ...]
    event_digest_sha256: str

    def __post_init__(self) -> None:
        if self.reason_code not in VALID_CIRCUIT_BREAKER_REASONS:
            raise ValueError(f"invalid_circuit_breaker_reason_code:{self.reason_code}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "circuit_breaker_tripped": self.circuit_breaker_tripped,
            "reason_code": self.reason_code,
            "streak_count": self.streak_count,
            "threshold": self.threshold,
            "turn": self.turn,
            "remediation_tools": list(self.remediation_tools),
            "event_digest_sha256": self.event_digest_sha256,
        }

    def to_span_attributes(self) -> dict[str, Any]:
        return {
            "aristoteles.techne.circuit_breaker_tripped": self.circuit_breaker_tripped,
            "aristoteles.techne.circuit_breaker_reason_code": self.reason_code,
            "aristoteles.techne.circuit_breaker_streak_count": self.streak_count,
            "aristoteles.techne.turn": self.turn,
            "aristoteles.artifact.sha256": self.event_digest_sha256,
        }


class CircuitBreakerTrippedError(RuntimeError):
    """Raised when a live trajectory breaches a deterministic circuit-breaker budget."""

    def __init__(self, anomaly: TrajectoryAnomalyRecord) -> None:
        self.anomaly = anomaly
        super().__init__(
            f"circuit_breaker_tripped:{anomaly.reason_code}:streak={anomaly.streak_count}"
        )


class TrajectoryCircuitBreaker:
    """Live & batch trajectory circuit breaker for `praxis-eval` (`TECHNE-125`)."""

    def __init__(
        self,
        *,
        max_compile_fail_streak: int = DEFAULT_MAX_COMPILE_FAIL_STREAK,
        cpg_slice_repeat_threshold: int = DEFAULT_CPG_SLICE_REPEAT_THRESHOLD,
        invariant_repair_fail_threshold: int = DEFAULT_INVARIANT_REPAIR_FAIL_THRESHOLD,
        telemetry: TelemetryRecorder | None = None,
    ) -> None:
        if max_compile_fail_streak < 1:
            raise ValueError("max_compile_fail_streak must be >= 1")
        if cpg_slice_repeat_threshold < 2:
            raise ValueError("cpg_slice_repeat_threshold must be >= 2")
        if invariant_repair_fail_threshold < 1:
            raise ValueError("invariant_repair_fail_threshold must be >= 1")

        self.max_compile_fail_streak = max_compile_fail_streak
        self.cpg_slice_repeat_threshold = cpg_slice_repeat_threshold
        self.invariant_repair_fail_threshold = invariant_repair_fail_threshold
        self.telemetry = telemetry

        self.compile_fail_streak: int = 0
        self.last_cpg_cursor_sha256: str | None = None
        self.cpg_cursor_repeat_streak: int = 0
        self.invariant_repair_fail_streak: int = 0
        self.turn_counter: int = 0
        self.anomaly: TrajectoryAnomalyRecord | None = None
        self.anomalies: list[TrajectoryAnomalyRecord] = []

    @property
    def tripped(self) -> bool:
        return self.anomaly is not None

    def _trip(
        self,
        *,
        reason_code: str,
        streak_count: int,
        threshold: int,
        remediation_tools: tuple[str, ...],
        event_digest_sha256: str,
        turn: int,
    ) -> TrajectoryAnomalyRecord:
        record = TrajectoryAnomalyRecord(
            schema=ANOMALY_SCHEMA,
            circuit_breaker_tripped=True,
            reason_code=reason_code,
            streak_count=streak_count,
            threshold=threshold,
            turn=turn,
            remediation_tools=remediation_tools,
            event_digest_sha256=event_digest_sha256,
        )
        if self.anomaly is None:
            self.anomaly = record
        self.anomalies.append(record)
        if self.telemetry is not None:
            self.telemetry.record_circuit_breaker_anomaly(
                reason_code=record.reason_code,
                streak_count=record.streak_count,
                turn=record.turn,
                event_digest_sha256=record.event_digest_sha256,
            )
        return record

    def check_or_raise(self) -> None:
        if self.anomaly is not None:
            raise CircuitBreakerTrippedError(self.anomaly)

    def observe_edit_compile(
        self,
        *,
        compile_ok: bool,
        diagnostics_sha256: str | None = None,
        turn: int | None = None,
    ) -> TrajectoryAnomalyRecord | None:
        """Record the outcome of an edit+compile step (Rule 1 / `SAB-TECHNE-03`)."""
        self.turn_counter = self.turn_counter + 1 if turn is None else int(turn)
        if compile_ok:
            self.compile_fail_streak = 0
            return None
        self.compile_fail_streak += 1
        if self.compile_fail_streak > self.max_compile_fail_streak:
            digest = diagnostics_sha256 or sha256_hex({
                "reason": REASON_COMPILE_FAIL_SPIRAL,
                "streak": self.compile_fail_streak,
                "turn": self.turn_counter,
            })
            return self._trip(
                reason_code=REASON_COMPILE_FAIL_SPIRAL,
                streak_count=self.compile_fail_streak,
                threshold=self.max_compile_fail_streak,
                remediation_tools=("cognitive-lsp/type_and_trait_bounds", "basanos-mcp/macro_and_layout_expand"),
                event_digest_sha256=digest,
                turn=self.turn_counter,
            )
        return None

    def observe_tool_call(
        self,
        *,
        tool_name: str,
        outcome: str = "ok",
        arguments: Mapping[str, Any] | None = None,
        cursor: str | None = None,
        arguments_sha256: str | None = None,
        compile_ok: bool | None = None,
        turn: int | None = None,
    ) -> TrajectoryAnomalyRecord | None:
        """Observe one tool invocation and evaluate all 3 deterministic circuit-breaker rules."""
        self.turn_counter = self.turn_counter + 1 if turn is None else int(turn)
        short = _short_tool(tool_name)
        digest = arguments_sha256 or sha256_hex(
            {"tool": short, "cursor": cursor} if cursor is not None else (arguments or {"tool": short})
        )

        # Rule 1 reset: diagnostic type/macro inspection clears uninspected compile-fail streak.
        if short in _DIAGNOSTIC_INSPECTION_TOOLS and outcome == "ok":
            self.compile_fail_streak = 0
            return None

        # Rule 1 increment if a compile/diagnostics tool reports failure.
        if short in _COMPILE_CHECK_TOOLS:
            if compile_ok is False or outcome in ("tool_error", "protocol_error"):
                return self.observe_edit_compile(
                    compile_ok=False,
                    diagnostics_sha256=digest,
                    turn=self.turn_counter,
                )
            if compile_ok is True:
                self.compile_fail_streak = 0
                return None

        # Rule 2: Repeated identical cpg_slice cursor (>= 3).
        if short in _CPG_SLICE_TOOLS:
            cursor_digest = (
                sha256_hex({"cursor": cursor})
                if cursor is not None
                else (arguments_sha256 or sha256_hex(arguments or {}))
            )
            if cursor_digest == self.last_cpg_cursor_sha256:
                self.cpg_cursor_repeat_streak += 1
            else:
                self.last_cpg_cursor_sha256 = cursor_digest
                self.cpg_cursor_repeat_streak = 1
            if self.cpg_cursor_repeat_streak >= self.cpg_slice_repeat_threshold:
                return self._trip(
                    reason_code=REASON_CPG_SLICE_CURSOR_LOOP,
                    streak_count=self.cpg_cursor_repeat_streak,
                    threshold=self.cpg_slice_repeat_threshold,
                    remediation_tools=("cognitive-lsp/symbol_outline", "cognitive-lsp/references_and_callers"),
                    event_digest_sha256=cursor_digest,
                    turn=self.turn_counter,
                )
            return None

        # Rule 3 reset: calling coverage_blocker_diagnose clears blind invariant-repair retry counter.
        if short in _COVERAGE_DIAGNOSE_TOOLS and outcome == "ok":
            self.invariant_repair_fail_streak = 0
            return None

        # Rule 3: 2 failed prepare_invariant_repairs retries without coverage_blocker_diagnose.
        if short in _INVARIANT_REPAIR_TOOLS:
            if outcome == "ok":
                self.invariant_repair_fail_streak = 0
                return None
            self.invariant_repair_fail_streak += 1
            if self.invariant_repair_fail_streak >= self.invariant_repair_fail_threshold:
                return self._trip(
                    reason_code=REASON_INVARIANT_REPAIR_BLIND_RETRY,
                    streak_count=self.invariant_repair_fail_streak,
                    threshold=self.invariant_repair_fail_threshold,
                    remediation_tools=("basanos-mcp/coverage_blocker_diagnose",),
                    event_digest_sha256=digest,
                    turn=self.turn_counter,
                )
            return None

        return None

    def observe_span(self, span: TelemetrySpan | Mapping[str, Any]) -> TrajectoryAnomalyRecord | None:
        """Evaluate an ADR-0014 ``TelemetrySpan`` or decoded ``traces.parquet`` row."""
        row = span.to_row() if isinstance(span, TelemetrySpan) else dict(span)
        raw_attrs = row.get("attributes_json")
        attrs: dict[str, Any] = {}
        if isinstance(raw_attrs, str) and raw_attrs:
            parsed = json.loads(raw_attrs)
            if isinstance(parsed, dict):
                attrs = parsed
        outcome = row.get("mcp_tool_outcome")
        if outcome is None:
            return None
        tool_name = str(attrs.get("aristoteles.tool.name") or row.get("name") or "")
        args_sha = str(row.get("aristoteles_tool_arguments_sha256") or "") or None
        raw_turn = attrs.get("aristoteles.techne.turn")
        turn = int(raw_turn) if isinstance(raw_turn, int) and not isinstance(raw_turn, bool) else None
        return self.observe_tool_call(
            tool_name=tool_name,
            outcome=str(outcome),
            arguments_sha256=args_sha,
            turn=turn,
        )


def evaluate_trajectory_circuit_breakers(
    spans: Sequence[TelemetrySpan | Mapping[str, Any]],
    *,
    max_compile_fail_streak: int = DEFAULT_MAX_COMPILE_FAIL_STREAK,
    cpg_slice_repeat_threshold: int = DEFAULT_CPG_SLICE_REPEAT_THRESHOLD,
    invariant_repair_fail_threshold: int = DEFAULT_INVARIANT_REPAIR_FAIL_THRESHOLD,
) -> TrajectoryAnomalyRecord | None:
    """Batch-evaluate a recorded span sequence and return the first tripped anomaly (or None)."""
    breaker = TrajectoryCircuitBreaker(
        max_compile_fail_streak=max_compile_fail_streak,
        cpg_slice_repeat_threshold=cpg_slice_repeat_threshold,
        invariant_repair_fail_threshold=invariant_repair_fail_threshold,
    )
    for item in spans:
        hit = breaker.observe_span(item)
        if hit is not None:
            return hit
    return None
