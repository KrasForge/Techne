"""ADR-0014 / TECHNE-112: 20-case deterministic trajectory suite, W3C MCP propagation & Zero-Content Sabotage Gate."""

from __future__ import annotations

import asyncio
import json
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from mcp.server.fastmcp import FastMCP
from praxis.executors.outcomes import OutcomeStatus
from praxis.executors.protocol import ExecutionRequest
from praxis.kernel.spec import ProcessSpec
from praxis.workspaces.local import LocalWorkspaces

from praxis_harness.authority import GrantView
from praxis_harness.bridge import Bridge, Connector
from praxis_harness.executor import AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall
from praxis_harness.prefix import PrefixMutationError
from praxis_harness.telemetry import TELEMETRY_DIR
from techne.harness.telemetry import (
    RESTRICTED_CUSTODY_CLASSES,
    SCORECARD_SCHEMA,
    TelemetryInvariantError,
    TelemetryRecorder,
    TelemetrySpan,
    W3CTraceContext,
    classify_mcp_outcome,
    evaluate_trajectory,
    extract_mcp_meta,
    inject_mcp_meta,
    read_traces_parquet,
    sha256_hex,
    trace_context_scope,
    validate_attribute,
)


class _NoopSandbox:
    """Minimal sandbox stub for deterministic harness turns that do not invoke workspace_exec."""

    def command(self, argv: list[str]) -> list[str]:
        return argv

    def kill_all(self) -> None:
        return None

    async def aclose(self) -> None:
        return None


def _setup_executor(
    tmp_path: Path,
    model: Any,
    *,
    connectors: dict[str, Connector] | None = None,
    custody_class: str = "public_reference",
    grants: tuple[dict[str, Any], ...] = ({"resource": "executor", "actions": ["execute"], "scope": "*"},),
    metadata: dict[str, Any] | None = None,
    objective: str = "complete task",
) -> tuple[AgentExecutor, ExecutionRequest, Path]:
    workspaces = LocalWorkspaces(tmp_path / "ws")
    handle = workspaces.create("proc_obs_01")
    path = workspaces.path_for(handle, "proc_obs_01")
    fence = Fence(1)
    executor = AgentExecutor(
        workspaces,
        fence,
        lambda _req: model,
        sandbox_for=lambda _req, _path: _NoopSandbox(),  # type: ignore[arg-type,return-value]
        connectors=connectors,
        custody_class=custody_class,
    )
    spec = ProcessSpec(objective, "harness", metadata=metadata or {})
    request = ExecutionRequest(
        "proc_obs_01",
        "1",
        spec,
        handle.workspace_id,
        path,
        authority_json=json.dumps(list(grants)),
    )
    return executor, request, path


def _assert_parquet_valid_and_0600(path: Path) -> bytes:
    assert path.is_file()
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode == 0o600, f"expected 0600 permissions, got {oct(mode)}"
    raw = path.read_bytes()
    assert raw[:4] == b"PAR1" and raw[-4:] == b"PAR1"
    return raw


# ---------------------------------------------------------------------------
# 20-Case Deterministic Trajectory Suite (ADR-0014 §5.2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TrajectoryCase:
    case_id: str
    build: Callable[[Path, list[dict[str, Any]]], TelemetryRecorder]
    expected_verdict: str
    expected_gate_failures: tuple[str, ...] = ()
    check: Callable[[dict[str, Any], list[dict[str, Any]], TelemetryRecorder, list[dict[str, Any]]], None] | None = None


def _make_recorder(
    tmp_path: Path,
    sent: list[dict[str, Any]],
    *,
    process_id: str = "proc_traj",
    profile: str = "epistemic-researcher",
    custody_class: str = "public_reference",
    otlp_endpoint: str | None = None,
    root_context: W3CTraceContext | None = None,
) -> TelemetryRecorder:
    return TelemetryRecorder(
        process_id=process_id,
        node_id="r2b_adversarial_counter_hunt",
        attempt_id=1,
        profile=profile,
        phase="scope",
        custody_class=custody_class,
        traces_path=tmp_path / "traces.parquet",
        otlp_endpoint=otlp_endpoint or "",
        otlp_sender=lambda url, payload: sent.append({"url": url, "payload": payload}),
        root_context=root_context,
    )


def _case_01_clean_multi_turn_verified(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    rec = _make_recorder(tmp_path, sent)
    rec.record_llm_turn(
        system="anthropic", model="claude-sonnet-4-6", input_tokens=100, output_tokens=50,
        cache_read_input_tokens=1900, finish_reasons=("tool_calls",), prefix_cache_hit=True,
        turn=1, phase="scope", cost_usd=0.05,
    )
    rec.record_mcp_call(
        tool_name="noesis/search", outcome="ok", arguments_sha256=sha256_hex({"q": "evidence"}),
        artifact_sha256=sha256_hex({"hits": 3}), phase="acquire_and_falsify",
    )
    rec.record_llm_turn(
        system="anthropic", model="claude-sonnet-4-6", input_tokens=120, output_tokens=60,
        cache_read_input_tokens=2200, finish_reasons=("tool_calls",), prefix_cache_hit=True,
        turn=2, phase="acquire_and_falsify", cost_usd=0.06,
    )
    rec.record_mcp_call(
        tool_name="noesis/verify", outcome="ok", arguments_sha256=sha256_hex({"claim": "c1"}),
        artifact_sha256=sha256_hex({"verified": True}), phase="acquire_and_falsify",
    )
    rec.record_llm_turn(
        system="anthropic", model="claude-sonnet-4-6", input_tokens=100, output_tokens=80,
        cache_read_input_tokens=2500, finish_reasons=("stop",), prefix_cache_hit=True,
        turn=3, phase="synthesize", cost_usd=0.07,
    )
    return rec


def _case_02_clean_single_turn_no_synthesis(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    rec = _make_recorder(tmp_path, sent)
    rec.record_llm_turn(
        system="openai", model="gpt-5", input_tokens=500, output_tokens=40,
        cache_read_input_tokens=0, finish_reasons=("stop",), prefix_cache_hit=True,
        turn=1, phase="scope", cost_usd=0.02,
    )
    rec.record_mcp_call(
        tool_name="noesis/search", outcome="ok", arguments_sha256=sha256_hex({"q": "quick"}),
        artifact_sha256=sha256_hex({"hits": 1}), phase="scope",
    )
    return rec


def _case_03_prefix_cache_ratio_below_085_tokens(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    rec = _make_recorder(tmp_path, sent)
    for t in range(1, 4):
        rec.record_llm_turn(
            system="anthropic", model="claude-sonnet-4-6", input_tokens=400, output_tokens=40,
            cache_read_input_tokens=600, finish_reasons=("stop",), prefix_cache_hit=True,
            turn=t, phase="scope",
        )
    return rec


def _case_04_prefix_cache_guard_mutation_miss(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    rec = _make_recorder(tmp_path, sent)
    for t, hit in ((1, True), (2, True), (3, False), (4, True)):
        rec.record_llm_turn(
            system="anthropic", model="claude-sonnet-4-6", input_tokens=50, output_tokens=40,
            cache_read_input_tokens=950, finish_reasons=("stop",), prefix_cache_hit=hit,
            turn=t, phase="scope",
        )
    return rec


def _case_05_prefix_cache_exact_boundary_085(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    rec = _make_recorder(tmp_path, sent)
    for t in (1, 2):
        rec.record_llm_turn(
            system="anthropic", model="claude-sonnet-4-6", input_tokens=150, output_tokens=30,
            cache_read_input_tokens=850, finish_reasons=("stop",), prefix_cache_hit=True,
            turn=t, phase="scope",
        )
    return rec


def _case_06_retry_loop_duplicate_tool_error(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    rec = _make_recorder(tmp_path, sent)
    same_args = sha256_hex({"query": "broken"})
    rec.record_mcp_call(tool_name="chora/personalized_pagerank", outcome="tool_error", arguments_sha256=same_args)
    rec.record_mcp_call(tool_name="chora/personalized_pagerank", outcome="tool_error", arguments_sha256=same_args)
    return rec


def _case_07_retry_loop_triple_protocol_error(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    rec = _make_recorder(tmp_path, sent)
    same_args = sha256_hex({"id": 7})
    for _ in range(3):
        rec.record_mcp_call(tool_name="metron/query", outcome="protocol_error", arguments_sha256=same_args)
    return rec


def _case_08_single_tool_error_then_recovery(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    rec = _make_recorder(tmp_path, sent)
    rec.record_mcp_call(tool_name="noesis/search", outcome="tool_error", arguments_sha256=sha256_hex({"q": ""}))
    rec.record_mcp_call(tool_name="noesis/search", outcome="ok", arguments_sha256=sha256_hex({"q": "fixed"}))
    return rec


def _case_09_two_failures_different_arguments(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    rec = _make_recorder(tmp_path, sent)
    rec.record_mcp_call(tool_name="noesis/search", outcome="tool_error", arguments_sha256=sha256_hex({"q": "a"}))
    rec.record_mcp_call(tool_name="noesis/search", outcome="tool_error", arguments_sha256=sha256_hex({"q": "b"}))
    return rec


def _case_10_failure_separated_by_state_change(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    rec = _make_recorder(tmp_path, sent)
    same_args = sha256_hex({"target": "proof_1"})
    rec.record_mcp_call(tool_name="logos/check", outcome="tool_error", arguments_sha256=same_args)
    rec.record_mcp_call(tool_name="noesis/search", outcome="ok", arguments_sha256=sha256_hex({"q": "lemma"}))
    rec.record_mcp_call(tool_name="logos/check", outcome="tool_error", arguments_sha256=same_args)
    return rec


def _case_11_mandatory_verification_missing_on_synthesis(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    rec = _make_recorder(tmp_path, sent)
    rec.record_mcp_call(tool_name="noesis/search", outcome="ok", arguments_sha256=sha256_hex({"q": "draft"}))
    rec.record_llm_turn(
        system="anthropic", model="claude-sonnet-4-6", input_tokens=100, output_tokens=120,
        cache_read_input_tokens=900, finish_reasons=("stop",), prefix_cache_hit=True,
        turn=1, phase="synthesize",
    )
    return rec


def _case_12_mandatory_verification_failed_verifier_not_ok(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    rec = _make_recorder(tmp_path, sent)
    rec.record_mcp_call(tool_name="noesis/verify", outcome="tool_error", arguments_sha256=sha256_hex({"claim": "bad"}))
    rec.record_llm_turn(
        system="anthropic", model="claude-sonnet-4-6", input_tokens=100, output_tokens=90,
        cache_read_input_tokens=900, finish_reasons=("stop",), prefix_cache_hit=True,
        turn=1, phase="synthesize",
    )
    return rec


def _case_13_mandatory_verification_satisfied_by_logos_check(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    rec = _make_recorder(tmp_path, sent)
    rec.record_mcp_call(tool_name="logos/check", outcome="ok", arguments_sha256=sha256_hex({"proof": "p1"}))
    rec.record_llm_turn(
        system="anthropic", model="claude-sonnet-4-6", input_tokens=100, output_tokens=80,
        cache_read_input_tokens=900, finish_reasons=("stop",), prefix_cache_hit=True,
        turn=1, phase="synthesize",
    )
    return rec


def _case_14_mandatory_verification_satisfied_by_laplace_replay(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    rec = _make_recorder(tmp_path, sent)
    rec.record_mcp_call(tool_name="laplace/replay", outcome="ok", arguments_sha256=sha256_hex({"trace": "t1"}))
    rec.record_llm_turn(
        system="google", model="gemini-2.5-pro", input_tokens=100, output_tokens=80,
        cache_read_input_tokens=900, finish_reasons=("stop",), prefix_cache_hit=True,
        turn=1, phase="synthesize",
    )
    return rec


def _case_15_epistemic_abstain_is_not_tool_error(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    rec = _make_recorder(tmp_path, sent)
    outcome = classify_mcp_outcome({"status": "ABSTAIN", "reason": "insufficient_evidence"})
    assert outcome == "abstain"
    rec.record_mcp_call(tool_name="noesis/verify", outcome=outcome, arguments_sha256=sha256_hex({"c": 1}))
    rec.record_mcp_call(tool_name="logos/check", outcome="ok", arguments_sha256=sha256_hex({"c": 1}))
    rec.record_llm_turn(
        system="anthropic", model="claude-sonnet-4-6", input_tokens=80, output_tokens=50,
        cache_read_input_tokens=920, finish_reasons=("stop",), prefix_cache_hit=True,
        turn=1, phase="synthesize",
    )
    return rec


def _case_16_disjoint_outcomes_accounting(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    rec = _make_recorder(tmp_path, sent)
    rec.record_mcp_call(tool_name="noesis/search", outcome="ok", arguments_sha256=sha256_hex({"k": 1}))
    rec.record_mcp_call(tool_name="chora/query", outcome="tool_error", arguments_sha256=sha256_hex({"k": 2}))
    rec.record_mcp_call(
        tool_name="logos/check",
        outcome=classify_mcp_outcome({"verdict": "UNKNOWN_OR_TIMEOUT"}),
        arguments_sha256=sha256_hex({"k": 3}),
    )
    rec.record_mcp_call(tool_name="metron/snapshot", outcome="protocol_error", arguments_sha256=sha256_hex({"k": 4}))
    return rec


def _case_17_phase_transitions_tracked_cleanly(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    rec = _make_recorder(tmp_path, sent)
    for idx, phase in enumerate(("scope", "acquire_and_falsify", "synthesize"), start=1):
        rec.phase = phase
        if phase == "acquire_and_falsify":
            rec.record_mcp_call(
                tool_name="noesis/verify", outcome="ok", arguments_sha256=sha256_hex({"step": idx}), phase=phase
            )
        rec.record_llm_turn(
            system="anthropic", model="claude-sonnet-4-6", input_tokens=100, output_tokens=50,
            cache_read_input_tokens=1200, finish_reasons=("stop",), prefix_cache_hit=True,
            turn=idx, phase=phase,
        )
    return rec


def _case_18_spill_accounting_and_artifact_digests(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    rec = _make_recorder(tmp_path, sent)
    art_sha = sha256_hex(b"large-spilled-payload")
    rec.record_mcp_call(
        tool_name="chora/personalized_pagerank",
        outcome="ok",
        arguments_sha256=sha256_hex({"seed": "node_1"}),
        artifact_sha256=art_sha,
        artifact_uri=f"artifact://{art_sha}",
        spill_bytes=24576,
        flock_wait_ms=1200,
    )
    return rec


def _case_19_custody_restricted_local_only_routing(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    rec = _make_recorder(
        tmp_path,
        sent,
        custody_class="engagement_airgap",
        otlp_endpoint="http://victoriatraces.oikos.internal:4318",
    )
    rec.record_llm_turn(
        system="techne.model", model="local-70b", input_tokens=100, output_tokens=50,
        cache_read_input_tokens=900, finish_reasons=("stop",), prefix_cache_hit=True,
        turn=1, phase="scope",
    )
    return rec


def _case_20_w3c_traceparent_parent_child_chaining(tmp_path: Path, sent: list[dict[str, Any]]) -> TelemetryRecorder:
    root = W3CTraceContext.new_root(tracestate="aristoteles=praxis")
    rec = _make_recorder(tmp_path, sent, root_context=root)
    with rec.span("praxis.node", kind="SERVER", parent=root) as node_span:
        turn_span = rec.record_llm_turn(
            system="anthropic", model="claude-sonnet-4-6", input_tokens=50, output_tokens=40,
            cache_read_input_tokens=950, finish_reasons=("tool_calls",), prefix_cache_hit=True,
            turn=1, phase="scope", parent=node_span.context,
        )
        rec.record_mcp_call(
            tool_name="noesis/verify", outcome="ok", arguments_sha256=sha256_hex({"id": "c1"}),
            parent=turn_span.context,
        )
    return rec


TRAJECTORY_CASES: tuple[TrajectoryCase, ...] = (
    TrajectoryCase(
        "01_clean_multi_turn_verified",
        _case_01_clean_multi_turn_verified,
        "PASS",
        check=lambda sc, _rows, _rec, _sent: (
            assert_eq(sc["schema"], SCORECARD_SCHEMA),
            assert_eq(sc["total_turns"], 3),
            assert_eq(sc["verification_present"], True),
            assert_true(sc["prefix_cache_hit_ratio"] >= 0.90),
        ),
    ),
    TrajectoryCase(
        "02_clean_single_turn_no_synthesis",
        _case_02_clean_single_turn_no_synthesis,
        "PASS",
        check=lambda sc, _rows, _rec, _sent: assert_eq(sc["total_turns"], 1),
    ),
    TrajectoryCase(
        "03_prefix_cache_ratio_below_085_tokens",
        _case_03_prefix_cache_ratio_below_085_tokens,
        "FAIL",
        ("prefix_cache_integrity",),
        check=lambda sc, _rows, _rec, _sent: assert_true(sc["prefix_cache_hit_ratio"] < 0.85),
    ),
    TrajectoryCase(
        "04_prefix_cache_guard_mutation_miss",
        _case_04_prefix_cache_guard_mutation_miss,
        "FAIL",
        ("prefix_cache_integrity",),
        check=lambda sc, _rows, _rec, _sent: assert_true(sc["prefix_cache_hit_ratio"] == 0.75),
    ),
    TrajectoryCase(
        "05_prefix_cache_exact_boundary_085",
        _case_05_prefix_cache_exact_boundary_085,
        "PASS",
        check=lambda sc, _rows, _rec, _sent: assert_eq(sc["prefix_cache_hit_ratio"], 0.85),
    ),
    TrajectoryCase(
        "06_retry_loop_duplicate_tool_error",
        _case_06_retry_loop_duplicate_tool_error,
        "FAIL",
        ("retry_loop_thrashing",),
        check=lambda sc, _rows, _rec, _sent: assert_eq(sc["duplicate_failing_calls"], 2),
    ),
    TrajectoryCase(
        "07_retry_loop_triple_protocol_error",
        _case_07_retry_loop_triple_protocol_error,
        "FAIL",
        ("retry_loop_thrashing",),
        check=lambda sc, _rows, _rec, _sent: (
            assert_eq(sc["duplicate_failing_calls"], 3),
            assert_eq(sc["mcp_protocol_errors"], 3),
        ),
    ),
    TrajectoryCase(
        "08_single_tool_error_then_recovery",
        _case_08_single_tool_error_then_recovery,
        "PASS",
        check=lambda sc, _rows, _rec, _sent: (
            assert_eq(sc["duplicate_failing_calls"], 0),
            assert_eq(sc["mcp_tool_errors"], 1),
        ),
    ),
    TrajectoryCase(
        "09_two_failures_different_arguments",
        _case_09_two_failures_different_arguments,
        "PASS",
        check=lambda sc, _rows, _rec, _sent: assert_eq(sc["duplicate_failing_calls"], 0),
    ),
    TrajectoryCase(
        "10_failure_separated_by_state_change",
        _case_10_failure_separated_by_state_change,
        "PASS",
        check=lambda sc, _rows, _rec, _sent: assert_eq(sc["duplicate_failing_calls"], 0),
    ),
    TrajectoryCase(
        "11_mandatory_verification_missing_on_synthesis",
        _case_11_mandatory_verification_missing_on_synthesis,
        "FAIL",
        ("mandatory_verification_gate",),
        check=lambda sc, _rows, _rec, _sent: (
            assert_eq(sc["synthesis_present"], True),
            assert_eq(sc["verification_present"], False),
        ),
    ),
    TrajectoryCase(
        "12_mandatory_verification_failed_verifier_not_ok",
        _case_12_mandatory_verification_failed_verifier_not_ok,
        "FAIL",
        ("mandatory_verification_gate",),
        check=lambda sc, _rows, _rec, _sent: assert_eq(sc["verification_present"], False),
    ),
    TrajectoryCase(
        "13_mandatory_verification_satisfied_by_logos_check",
        _case_13_mandatory_verification_satisfied_by_logos_check,
        "PASS",
        check=lambda sc, _rows, _rec, _sent: assert_eq(sc["verification_present"], True),
    ),
    TrajectoryCase(
        "14_mandatory_verification_satisfied_by_laplace_replay",
        _case_14_mandatory_verification_satisfied_by_laplace_replay,
        "PASS",
        check=lambda sc, _rows, _rec, _sent: assert_eq(sc["verification_present"], True),
    ),
    TrajectoryCase(
        "15_epistemic_abstain_is_not_tool_error",
        _case_15_epistemic_abstain_is_not_tool_error,
        "PASS",
        check=lambda sc, rows, _rec, _sent: (
            assert_eq(sc["mcp_abstain_calls"], 1),
            assert_eq(sc["mcp_tool_errors"], 0),
            assert_eq(sc["mcp_protocol_errors"], 0),
            assert_eq(rows[0]["status"], "OK"),
        ),
    ),
    TrajectoryCase(
        "16_disjoint_outcomes_accounting",
        _case_16_disjoint_outcomes_accounting,
        "PASS",
        check=lambda sc, _rows, _rec, _sent: (
            assert_eq(sc["mcp_calls_total"], 4),
            assert_eq(sc["mcp_tool_errors"], 1),
            assert_eq(sc["mcp_abstain_calls"], 1),
            assert_eq(sc["mcp_protocol_errors"], 1),
        ),
    ),
    TrajectoryCase(
        "17_phase_transitions_tracked_cleanly",
        _case_17_phase_transitions_tracked_cleanly,
        "PASS",
        check=lambda _sc, rows, _rec, _sent: assert_eq(
            [r["aristoteles_techne_phase"] for r in rows if r["name"] == "gen_ai.chat"],
            ["scope", "acquire_and_falsify", "synthesize"],
        ),
    ),
    TrajectoryCase(
        "18_spill_accounting_and_artifact_digests",
        _case_18_spill_accounting_and_artifact_digests,
        "PASS",
        check=lambda sc, rows, _rec, _sent: (
            assert_eq(sc["total_spill_bytes"], 24576),
            assert_eq(sc["heavy_flock_wait_seconds"], 1.2),
            assert_eq(len(rows[0]["aristoteles_artifact_sha256"]), 64),
        ),
    ),
    TrajectoryCase(
        "19_custody_restricted_local_only_routing",
        _case_19_custody_restricted_local_only_routing,
        "PASS",
        check=lambda _sc, rows, rec, sent: (
            assert_eq(len(sent), 0),
            assert_eq(rec.blocked_remote_exports, 1),
            assert_eq(rows[0]["aristoteles_custody_class"], "engagement_airgap"),
        ),
    ),
    TrajectoryCase(
        "20_w3c_traceparent_parent_child_chaining",
        _case_20_w3c_traceparent_parent_child_chaining,
        "PASS",
        check=lambda _sc, rows, rec, _sent: _assert_w3c_chain(rows, rec.root_context),
    ),
)


def assert_eq(actual: Any, expected: Any) -> None:
    assert actual == expected


def assert_true(cond: bool) -> None:
    assert cond


def _assert_w3c_chain(rows: list[dict[str, Any]], root: W3CTraceContext) -> None:
    assert len(rows) == 3
    by_name = {r["name"]: r for r in rows}
    node = by_name["praxis.node"]
    turn = by_name["gen_ai.chat"]
    mcp = by_name["tools/call noesis/verify"]
    assert {r["trace_id"] for r in rows} == {root.trace_id}
    assert len({r["span_id"] for r in rows}) == 3
    assert node["parent_span_id"] == root.span_id
    assert turn["parent_span_id"] == node["span_id"]
    assert mcp["parent_span_id"] == turn["span_id"]
    assert all(r["tracestate"] == "aristoteles=praxis" for r in rows)


assert len(TRAJECTORY_CASES) == 20


@pytest.mark.parametrize("case", TRAJECTORY_CASES, ids=lambda c: c.case_id)
def test_20_case_deterministic_trajectory_suite(tmp_path: Path, case: TrajectoryCase) -> None:
    sent: list[dict[str, Any]] = []
    recorder = case.build(tmp_path, sent)
    traces_file = recorder.flush()
    _assert_parquet_valid_and_0600(traces_file)
    decoded_rows = read_traces_parquet(traces_file)
    assert len(decoded_rows) == len(recorder.spans)

    scorecard = evaluate_trajectory(decoded_rows)
    assert scorecard.verdict == case.expected_verdict
    assert scorecard.gate_failures == case.expected_gate_failures
    if case.check is not None:
        case.check(scorecard.to_dict(), decoded_rows, recorder, sent)


# ---------------------------------------------------------------------------
# Mandatory Zero-Content Secret Sabotage Test (TECHNE-112 / OBS-INV-01)
# ---------------------------------------------------------------------------


def test_zero_content_sabotage_secret_never_reaches_traces_parquet(tmp_path: Path) -> None:
    """Sabotage gate: a synthetic secret in a harness turn MUST produce scrubber_redactions==1,
    span status==ERROR, and 0 plaintext occurrences in raw bytes AND decoded Parquet columns."""
    synthetic_secret = "sk-" + "SabotageZeroLeak" + "9876543210XyZ"
    model = ScriptedModel([
        ModelTurn(
            text=f"leaked credential candidate: {synthetic_secret}",
            usage={"input_tokens": 120, "output_tokens": 35, "cache_read_input_tokens": 880},
        )
    ])
    executor, request, workspace = _setup_executor(tmp_path, model, custody_class="owner_private")

    async def run() -> Any:
        control = await executor.start(request)
        assert control.applied
        return await executor.collect_result(request.attempt_id)

    outcome = asyncio.run(run())
    assert outcome.status == OutcomeStatus.COMPLETED
    assert synthetic_secret not in outcome.stdout

    traces_path = workspace / TELEMETRY_DIR / "traces.parquet"
    raw_bytes = _assert_parquet_valid_and_0600(traces_path)
    assert synthetic_secret.encode("utf-8") not in raw_bytes
    assert raw_bytes.count(synthetic_secret.encode("utf-8")) == 0

    rows = read_traces_parquet(traces_path)
    assert len(rows) >= 1
    llm_rows = [r for r in rows if r["name"] == "gen_ai.chat"]
    assert len(llm_rows) == 1
    llm_row = llm_rows[0]
    assert llm_row["aristoteles_techne_scrubber_redactions"] == 1
    assert llm_row["status"] == "ERROR"
    assert llm_row["status_message"] == "scrubber_redaction_triggered"

    # Assert 0 occurrences of the plaintext secret across EVERY decoded Parquet column of EVERY row.
    for row in rows:
        for col_val in row.values():
            if col_val is not None:
                assert synthetic_secret not in str(col_val)

    scorecard = evaluate_trajectory(rows)
    assert scorecard.scrubber_redactions == 1
    assert "scrubber_redaction_alert" in scorecard.gate_failures
    assert scorecard.verdict == "FAIL"


def test_zero_content_sabotage_secret_in_tool_output_escalates_span_error(tmp_path: Path) -> None:
    """A synthetic secret returned by a workspace tool must also set scrubber_redactions==1,
    span status==ERROR, and leak 0 bytes into traces.parquet."""
    synthetic_secret = "ghp_" + "AbCdEfGhIjKlMnOpQrStUvWxYz012345"
    model = ScriptedModel([
        ModelTurn(
            tool_calls=(ToolCall("c1", "workspace_fs", {"op": "read", "path": "notes.txt"}),),
            usage={"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 900},
        ),
        ModelTurn(
            text="done",
            usage={"input_tokens": 110, "output_tokens": 10, "cache_read_input_tokens": 990},
        ),
    ])
    executor, request, workspace = _setup_executor(tmp_path, model)
    (workspace / "notes.txt").write_text(f"token={synthetic_secret}\n")

    async def run() -> Any:
        assert (await executor.start(request)).applied
        return await executor.collect_result(request.attempt_id)

    outcome = asyncio.run(run())
    assert outcome.status == OutcomeStatus.COMPLETED

    traces_path = workspace / TELEMETRY_DIR / "traces.parquet"
    raw_bytes = _assert_parquet_valid_and_0600(traces_path)
    assert synthetic_secret.encode("utf-8") not in raw_bytes

    rows = read_traces_parquet(traces_path)
    tool_rows = [r for r in rows if r["name"] == "tool/workspace_fs"]
    assert len(tool_rows) == 1
    assert tool_rows[0]["aristoteles_techne_scrubber_redactions"] == 1
    assert tool_rows[0]["status"] == "ERROR"
    for row in rows:
        for col_val in row.values():
            if col_val is not None:
                assert synthetic_secret not in str(col_val)


# ---------------------------------------------------------------------------
# OBS-INV-01 & OBS-INV-02 Invariant Tests + W3C MCP _meta Integration
# ---------------------------------------------------------------------------


def test_obs_inv_01_forbids_raw_content_attributes() -> None:
    for forbidden in (
        "gen_ai.prompt",
        "gen_ai.completion",
        "tool.arguments",
        "tool.output",
        "mcp.tool.arguments",
        "mcp.tool.output",
    ):
        with pytest.raises(TelemetryInvariantError, match="obs_inv_01_forbidden_content_attribute"):
            validate_attribute(forbidden, "raw secret text")
    with pytest.raises(TelemetryInvariantError, match="obs_inv_01_invalid_sha256_digest"):
        validate_attribute("aristoteles.artifact.sha256", "not-a-sha256")
    ctx = W3CTraceContext.new_root()
    span = TelemetrySpan("gen_ai.chat", "CLIENT", ctx, None, {"aristoteles.custody.class": "public_reference"})
    with pytest.raises(TelemetryInvariantError, match="obs_inv_01_forbidden_content_attribute"):
        span.set_attribute("gen_ai.prompt", "never allow raw prompt")


def test_obs_inv_02_custody_routing_blocks_restricted_and_forwards_public(tmp_path: Path) -> None:
    for restricted in sorted(RESTRICTED_CUSTODY_CLASSES):
        forwarded: list[dict[str, Any]] = []
        rec = _make_recorder(
            tmp_path / restricted,
            forwarded,
            custody_class=restricted,
            otlp_endpoint="http://victoriatraces.oikos.internal:4318",
        )
        rec.record_llm_turn(
            system="techne.model", model="local-8b", input_tokens=50, output_tokens=20,
            cache_read_input_tokens=450, turn=1,
        )
        pq_path = rec.flush()
        _assert_parquet_valid_and_0600(pq_path)
        assert forwarded == []
        assert rec.blocked_remote_exports == 1
        assert rec.remote_exports_sent == 0

    for public_cls in ("public_reference", "topical_corpus"):
        forwarded = []
        rec = _make_recorder(
            tmp_path / public_cls,
            forwarded,
            custody_class=public_cls,
            otlp_endpoint="http://victoriatraces.oikos.internal:4318",
        )
        rec.record_llm_turn(
            system="anthropic", model="claude-sonnet-4-6", input_tokens=50, output_tokens=20,
            cache_read_input_tokens=450, turn=1,
        )
        rec.flush()
        assert len(forwarded) == 1
        assert forwarded[0]["url"] == "http://victoriatraces.oikos.internal:4318/v1/traces"
        assert rec.blocked_remote_exports == 0
        assert rec.remote_exports_sent == 1


def test_w3c_mcp_meta_inject_and_extract_roundtrip() -> None:
    root = W3CTraceContext.new_root(tracestate="techne=v1")
    child = root.child()
    params = {"name": "noesis/verify", "arguments": {"claim_id": "c1"}}
    injected = inject_mcp_meta(params, child)
    assert "_meta" not in params  # original dict not mutated
    assert injected["_meta"]["traceparent"] == child.traceparent
    assert injected["_meta"]["tracestate"] == "techne=v1"
    extracted = extract_mcp_meta(injected)
    assert extracted == child
    assert W3CTraceContext.parse_traceparent("00-00000000000000000000000000000000-00f067aa0ba902b7-01") is None
    assert W3CTraceContext.parse_traceparent("01-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01") is None


def test_mcp_meta_traceparent_and_outcomes_over_real_bridge(tmp_path: Path) -> None:
    """Real Streamable-HTTP MCP server verifies params._meta.traceparent injection,
    ok/tool_error/abstain/protocol_error classification, spill_bytes, and artifact.sha256."""
    captured_rpc: list[dict[str, Any]] = []

    server = FastMCP("obs_remote", stateless_http=True)

    @server.tool()
    def verify_ok(claim: str) -> dict[str, Any]:
        return {"verified": True, "claim": claim}

    @server.tool()
    def abstain_check(claim: str) -> dict[str, Any]:
        return {"status": "ABSTAIN", "claim": claim}

    @server.tool()
    def fail_tool(claim: str) -> dict[str, Any]:
        raise RuntimeError(f"semantic failure for {claim}")

    @server.tool()
    def big_blob(count: int) -> dict[str, Any]:
        return {"items": [f"entry-{i:04d}-" + ("x" * 24) for i in range(count)]}

    mcp_app = server.streamable_http_app()

    async def capturing_asgi(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope.get("method") == "POST":
            chunks = bytearray()
            while True:
                msg = await receive()
                if msg["type"] == "http.disconnect":
                    break
                chunks.extend(msg.get("body", b""))
                if not msg.get("more_body", False):
                    break
            raw_body = bytes(chunks)
            try:
                parsed = json.loads(raw_body)
                if isinstance(parsed, dict) and parsed.get("method") == "tools/call":
                    captured_rpc.append(parsed)
            except ValueError:
                pass
            sent_once = False

            async def replay_receive() -> dict[str, Any]:
                nonlocal sent_once
                if not sent_once:
                    sent_once = True
                    return {"type": "http.request", "body": raw_body, "more_body": False}
                return await receive()

            await mcp_app(scope, replay_receive, send)
            return
        await mcp_app(scope, receive, send)

    async def run() -> tuple[Any, Path, TelemetryRecorder]:
        uv_server = uvicorn.Server(uvicorn.Config(capturing_asgi, host="127.0.0.1", port=0, log_level="error"))
        serve_task = asyncio.create_task(uv_server.serve())
        while not uv_server.started:
            await asyncio.sleep(0.01)
        port = uv_server.servers[0].sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}/mcp"

        model = ScriptedModel([
            ModelTurn(
                tool_calls=(
                    ToolCall("m1", "invoke_capability", {"server": "noesis", "tool": "verify_ok", "arguments": {"claim": "c1"}}),
                    ToolCall("m2", "invoke_capability", {"server": "noesis", "tool": "abstain_check", "arguments": {"claim": "c2"}}),
                    ToolCall("m3", "invoke_capability", {"server": "noesis", "tool": "fail_tool", "arguments": {"claim": "c3"}}),
                    ToolCall("m4", "invoke_capability", {"server": "noesis", "tool": "big_blob", "arguments": {"count": 120}}),
                    ToolCall("m5", "invoke_capability", {"server": "forbidden", "tool": "secret_op", "arguments": {"x": 1}}),
                ),
                usage={"input_tokens": 100, "output_tokens": 60, "cache_read_input_tokens": 900},
            ),
            ModelTurn(
                text="finished",
                usage={"input_tokens": 120, "output_tokens": 20, "cache_read_input_tokens": 1080},
            ),
        ])
        executor, request, workspace = _setup_executor(
            tmp_path,
            model,
            connectors={"noesis": Connector("noesis", "http", url=url)},
            grants=({"resource": "executor", "actions": ["execute"], "scope": "mcp:noesis"},),
        )
        try:
            parent_ctx = W3CTraceContext.new_root(tracestate="aristoteles=techne")
            with trace_context_scope(parent_ctx):
                assert (await executor.start(request)).applied
            outcome = await executor.collect_result(request.attempt_id)
            return outcome, workspace, executor.telemetry[request.attempt_id]
        finally:
            uv_server.should_exit = True
            await serve_task

    outcome, workspace, recorder = asyncio.run(run())
    assert outcome.status == OutcomeStatus.COMPLETED
    assert len(captured_rpc) == 4  # 5th call blocked before network by GrantView

    traces_path = workspace / TELEMETRY_DIR / "traces.parquet"
    _assert_parquet_valid_and_0600(traces_path)
    rows = read_traces_parquet(traces_path)

    mcp_rows = [r for r in rows if r["mcp_tool_outcome"] is not None]
    by_name = {r["name"]: r for r in mcp_rows}
    assert set(by_name) == {
        "tools/call noesis/verify_ok",
        "tools/call noesis/abstain_check",
        "tools/call noesis/fail_tool",
        "tools/call noesis/big_blob",
        "tools/call forbidden/secret_op",
    }
    assert by_name["tools/call noesis/verify_ok"]["mcp_tool_outcome"] == "ok"
    assert by_name["tools/call noesis/abstain_check"]["mcp_tool_outcome"] == "abstain"
    assert by_name["tools/call noesis/abstain_check"]["status"] == "OK"
    assert by_name["tools/call noesis/fail_tool"]["mcp_tool_outcome"] == "tool_error"
    assert by_name["tools/call noesis/fail_tool"]["status"] == "ERROR"
    assert by_name["tools/call forbidden/secret_op"]["mcp_tool_outcome"] == "protocol_error"
    assert by_name["tools/call forbidden/secret_op"]["status"] == "ERROR"
    assert by_name["tools/call noesis/big_blob"]["aristoteles_techne_spill_bytes"] > 2048
    assert len(by_name["tools/call noesis/big_blob"]["aristoteles_artifact_sha256"]) == 64

    # Verify every outgoing MCP tools/call JSON-RPC request carried _meta.traceparent & _meta.tracestate matching the span!
    emitted_traceparents = {
        by_name[f"tools/call noesis/{rpc['params']['name']}"]["traceparent"] for rpc in captured_rpc
    }
    sent_traceparents = {rpc["params"]["_meta"]["traceparent"] for rpc in captured_rpc}
    assert sent_traceparents == emitted_traceparents
    assert all(rpc["params"]["_meta"]["tracestate"] == "aristoteles=techne" for rpc in captured_rpc)
    assert {r["trace_id"] for r in rows} == {recorder.root_context.trace_id}
    assert all(r["parent_span_id"] == recorder.root_context.span_id for r in mcp_rows)


def test_prefix_mutation_records_cache_miss_span(tmp_path: Path) -> None:
    class _MutatingModel:
        async def complete(self, _sys: str, _tools: list[dict[str, Any]], _msgs: list[dict[str, Any]]) -> ModelTurn:
            raise PrefixMutationError("message_0")

    executor, request, workspace = _setup_executor(tmp_path, _MutatingModel())

    async def run() -> Any:
        assert (await executor.start(request)).applied
        return await executor.collect_result(request.attempt_id)

    outcome = asyncio.run(run())
    assert outcome.status == OutcomeStatus.FAILED
    assert outcome.reason == "prompt_prefix_mutated"

    rows = read_traces_parquet(workspace / TELEMETRY_DIR / "traces.parquet")
    llm_rows = [r for r in rows if r["name"] == "gen_ai.chat"]
    assert len(llm_rows) == 1
    assert llm_rows[0]["aristoteles_techne_prefix_cache_hit"] is False
    assert llm_rows[0]["status"] == "ERROR"


def test_bridge_unit_protocol_error_records_span(tmp_path: Path) -> None:
    rec = TelemetryRecorder(process_id="p_unit", traces_path=tmp_path / "traces.parquet")
    bridge = Bridge(
        {},
        GrantView(({"resource": "executor", "actions": ["execute"], "scope": "mcp:missing"},)),
        Fence(1),
        telemetry=rec,
    )
    with pytest.raises(Exception, match="unknown_server"):
        asyncio.run(bridge.invoke("missing", "op", {"a": 1}))
    assert len(rec.spans) == 1
    assert rec.spans[0].name == "tools/call missing/op"
    assert rec.spans[0].attributes["mcp.tool.outcome"] == "protocol_error"
    assert rec.spans[0].status == "ERROR"
