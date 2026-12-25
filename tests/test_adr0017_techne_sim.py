"""ADR-0017 (`TECHNE-130` Techne side, `KrasForge/Techne#117`) verification suite.

Covers:
1. Schema-locked `techne.sim` Chora C++17 backend adapters:
   - `chora/validate_model`
   - `chora/run_sweep`
   - `chora/analyze_csr`
2. `CHORA-INV-03` provenance pre-flight gates:
   - `unbound` parameter halts before trajectory 0 -> `needs_parameters`
   - disallowed `caller_assumed` parameter halts before trajectory 0 -> `provenance_rejected`
   - explicit `allow_caller_assumed: true` permitted and tagged `exploratory_assumptions: True`
3. Automatic `< 2,048` byte spill containment to `.praxis/artifacts/<sha256>.json` (and custom
   `techne.capture` spill directories) returning compact `< 2,048` byte `techne.spill-digest-v1`
   quantile / witness / `CHORAVP1` summary pointers.
4. `PrefixGuard` preservation (`prefix_cache_hit_ratio >= 0.85`) across multi-turn `AgentExecutor`
   runs using `sim-system` profile over live in-process HTTP MCP (`_NoSignalServer`).
5. Zero-content ADR-0014 trace propagation: W3C `_meta.traceparent` forwarded into outbound Chora
   requests with `aristoteles.oikos.flock_wait_ms` & `aristoteles.chora.lane` recorded and zero
   raw model payloads or trajectory tables in `traces.parquet` (0600) or OTLP JSON.
6. `tests/fixtures/suite_mcp.py` and profile lint wiring.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import stat
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from jsonschema import Draft202012Validator
from praxis.executors.outcomes import OutcomeStatus
from praxis.executors.protocol import ExecutionRequest
from praxis.kernel.spec import ProcessSpec
from praxis.workspaces.local import LocalWorkspaces

from praxis_harness.bridge import Connector
from praxis_harness.executor import AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall
from praxis_harness.prefix import PrefixGuard, canonical as canonical_prefix
from praxis_harness.profiles import ProfileLibrary, lint, load_profile
from praxis_harness.routing import Price
from praxis_harness.spill import SPILL_BYTES, read_slice, size as payload_size
from praxis_harness.telemetry import TELEMETRY_DIR
from praxis_harness.tools import TOOL_SCHEMAS
from techne.contract import ContractError
from techne.harness import (
    CANONICAL_ATTRIBUTE_KEYS,
    CHORA_TOOL_REGISTRY,
    CHORA_TOOL_SCHEMAS,
    FORBIDDEN_CONTENT_KEYS,
    TelemetryInvariantError,
    TelemetryRecorder,
    W3CTraceContext,
    evaluate_trajectory,
    read_traces_parquet,
    scrub_span_attributes,
    trace_context_scope,
    validate_attribute,
)
from techne.sim import (
    CHORA_CSR_SCHEMA,
    CHORA_MODEL_SCHEMA,
    CHORA_RECEIPT_SCHEMA,
    CHORA_VP1_MAGIC,
    CHORA_VP1_RECORD_STRIDE,
    CHORA_WITNESS_SCHEMA,
    ChoraSimAdapter,
    build_chora_mcp_server,
    compute_provenance_merkle_root,
    validate_csr_manifest,
    validate_model_manifest,
)

ROOT = Path(__file__).parents[1]
PROFILES_DIR = ROOT / "profiles"
PROFILES = ProfileLibrary.load(PROFILES_DIR)
SPILL_DIGEST_SCHEMA = Draft202012Validator(json.loads((ROOT / "schemas" / "techne.spill-digest-v1.json").read_text()))
PLAYBOOK_SCHEMA = Draft202012Validator(json.loads((ROOT / "schemas" / "techne.playbook-v1.json").read_text()))


class _NoSignalServer(uvicorn.Server):
    """Uvicorn server for in-process tests that never touches main-thread SIGINT/SIGTERM."""

    def install_signal_handlers(self) -> None:
        return None

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


class _NoopSandbox:
    def command(self, argv: list[str]) -> list[str]:
        return argv

    def kill_all(self) -> None:
        return None

    async def aclose(self) -> None:
        return None


def _assert_parquet_0600(path: Path) -> bytes:
    assert path.is_file()
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode == 0o600, f"expected 0600 permissions, got {oct(mode)}"
    raw = path.read_bytes()
    assert raw[:4] == b"PAR1" and raw[-4:] == b"PAR1"
    return raw


def _sample_model(
    *,
    trajectories: int = 128,
    master_seed: int = 20261225,
    flock_timeout_ms: float | None = 25000.0,
    solver_hold_ms: float = 14200.0,
    include_unbound: bool = False,
    include_caller_assumed: bool = False,
    allow_caller_assumed: bool = False,
    outputs: list[str] | None = None,
    secret_tag: str = "",
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "max_worktrees": {
            "type": "u64",
            "value": 12,
            "source_kind": "ast_extracted",
            "source_ref": f"repo://Praxis/src/praxis/worktree.py#L42{secret_tag}",
        },
        "solver_hold_ms_p95": {
            "type": "f64",
            "value": solver_hold_ms,
            "source_kind": "metron_attested",
            "source_digest": "sha256:" + "4a8b9c1d" * 8,
        },
    }
    if include_unbound:
        params["flock_timeout_ms"] = {
            "type": "u64",
            "status": "unbound",
            "source_kind": "unbound",
        }
    elif flock_timeout_ms is not None:
        params["flock_timeout_ms"] = {
            "type": "u64",
            "value": flock_timeout_ms,
            "source_kind": "noesis_cited",
            "source_ref": "doc:oikos-compact#p4",
        }
    if include_caller_assumed:
        params["arrival_burst_factor"] = {
            "type": "f64",
            "value": 2.5,
            "source_kind": "caller_assumed",
        }
    return {
        "schema": CHORA_MODEL_SCHEMA,
        "model_id": f"praxis_worktree_flock_contention{secret_tag}",
        "mode": "des_calendar",
        "determinism": {
            "master_seed": master_seed,
            "trajectories": trajectories,
            "horizon_ns": 600_000_000_000,
            "fp_contract": "off",
            "reduction": "fixed_tree_4",
        },
        "provenance_policy": {
            "allow_caller_assumed": allow_caller_assumed,
            "halt_on_unbound": True,
        },
        "parameters": params,
        "state": {
            "queued_solvers": {"type": "u64", "init": 0},
            "timed_out_runs": {"type": "u64", "init": 0},
        },
        "stochastic": {
            "hold_jitter": {"dist": "lognormal", "mu": 0.0, "sigma": 0.4},
        },
        "transitions": [
            {
                "id": "arrival",
                "trigger": "poisson_rate(0.25)",
                "expr": "queued_solvers' = queued_solvers + 1",
            }
        ],
        "invariants": [
            {
                "id": "inv_zero_flock_starvation",
                "expr": "timed_out_runs == 0",
                "margin_expr": "flock_timeout_ms - observed_wait_ms",
            }
        ],
        "outputs": outputs if outputs is not None else ["receipt", "min_violating_witness", "quantiles"],
    }


def _sample_csr(num_nodes: int = 8, *, operator: str = "pagerank", emit_choravp1: bool = True) -> dict[str, Any]:
    row_ptr = [0]
    col_idx: list[int] = []
    weights: list[float] = []
    for u in range(num_nodes):
        # Deterministic ring + chord topology
        col_idx.append((u + 1) % num_nodes)
        weights.append(0.75)
        if num_nodes >= 4:
            col_idx.append((u + 2) % num_nodes)
            weights.append(0.25)
        row_ptr.append(len(col_idx))
    return {
        "schema": CHORA_CSR_SCHEMA,
        "graph_id": f"kg_bitemporal_slice_{num_nodes}",
        "num_nodes": num_nodes,
        "row_ptr": row_ptr,
        "col_idx": col_idx,
        "weights": weights,
        "operator": operator,
        "master_seed": 77,
        "source_node": 0,
        "threshold": 0.5,
        "emit_choravp1": emit_choravp1,
        "custody_class": "topical_corpus",
        "valid_at": "2026-12-25T00:00:00Z",
        "known_at": "2026-12-25T12:00:00Z",
    }


# ---------------------------------------------------------------------------
# 1. CHORA-INV-03 Provenance Pre-Flight Gates & Schema-Locked Tool Validation
# ---------------------------------------------------------------------------


def test_validate_model_and_preflight_gates_unbound_and_caller_assumed(tmp_path: Path) -> None:
    remote_calls: list[str] = []

    def tracking_transport(tool: str, args: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
        remote_calls.append(tool)
        return {"schema": CHORA_RECEIPT_SCHEMA, "status": "verified_envelope", "approved": True}

    adapter = ChoraSimAdapter(workspace=tmp_path, transport=tracking_transport)

    # 1. Unbound parameter halts BEFORE trajectory 0 and BEFORE invoking remote backend!
    unbound_model = _sample_model(include_unbound=True)
    res_validate = adapter.validate_model(unbound_model)
    assert res_validate["schema"] == CHORA_RECEIPT_SCHEMA
    assert res_validate["status"] == "needs_parameters"
    assert res_validate["approved"] is False
    assert res_validate["trajectories_executed"] == 0
    assert res_validate["missing_parameters"] == ["flock_timeout_ms"]
    assert res_validate["lane"] == "fast"
    assert remote_calls == []

    # Same pre-flight gate halts chora/run_sweep before trajectory 0!
    res_sweep = adapter.run_sweep(unbound_model)
    assert res_sweep["status"] == "needs_parameters"
    assert res_sweep["trajectories_executed"] == 0
    assert res_sweep["missing_parameters"] == ["flock_timeout_ms"]
    assert remote_calls == []

    # 2. Disallowed caller_assumed parameter halts with provenance_rejected before trajectory 0!
    assumed_blocked = _sample_model(include_caller_assumed=True, allow_caller_assumed=False)
    res_rej = adapter.validate_model(assumed_blocked)
    assert res_rej["status"] == "provenance_rejected"
    assert res_rej["approved"] is False
    assert res_rej["trajectories_executed"] == 0
    assert res_rej["rejected_parameters"] == ["arrival_burst_factor"]
    assert remote_calls == []

    res_sweep_rej = adapter.run_sweep(assumed_blocked)
    assert res_sweep_rej["status"] == "provenance_rejected"
    assert res_sweep_rej["trajectories_executed"] == 0
    assert res_sweep_rej["rejected_parameters"] == ["arrival_burst_factor"]
    assert remote_calls == []

    # 3. Explicitly allowed caller_assumed passes and is tagged exploratory_assumptions=True!
    local_adapter = ChoraSimAdapter(workspace=tmp_path, mode="local")
    assumed_allowed = _sample_model(include_caller_assumed=True, allow_caller_assumed=True)
    res_ok = local_adapter.validate_model(assumed_allowed)
    assert res_ok["status"] == "verified_envelope"
    assert res_ok["approved"] is True
    assert res_ok["exploratory_assumptions"] is True
    assert res_ok["parameter_provenance_summary"]["caller_assumed"] == 1
    assert len(res_ok["model_sha256"]) == 64
    assert len(res_ok["input_provenance_merkle_root"]) == 64

    # 4. Mutating a single parameter digest invalidates input_provenance_merkle_root.
    m1 = _sample_model()
    m2 = _sample_model()
    m2["parameters"]["solver_hold_ms_p95"]["source_digest"] = "sha256:" + "f" * 64
    assert compute_provenance_merkle_root(m1["parameters"]) != compute_provenance_merkle_root(m2["parameters"])

    # 5. Schema-locked dispatch rejects unknown tools, extra args, and invalid manifests fail-closed.
    assert CHORA_TOOL_REGISTRY == ("chora/validate_model", "chora/run_sweep", "chora/analyze_csr")
    assert set(CHORA_TOOL_SCHEMAS) == set(CHORA_TOOL_REGISTRY)
    with pytest.raises(ContractError, match="unknown_chora_tool"):
        local_adapter.call_tool("chora/arbitrary_python", {})
    with pytest.raises(ContractError, match="invalid_chora_arguments"):
        local_adapter.call_tool("chora/validate_model", {"model": m1, "unexpected": True})
    with pytest.raises(ContractError, match="invalid_chora_model"):
        validate_model_manifest({"schema": "wrong-schema"})
    with pytest.raises(ContractError, match="invalid_chora_csr"):
        validate_csr_manifest({"schema": CHORA_CSR_SCHEMA, "graph_id": "bad", "num_nodes": 2, "row_ptr": [0, 1], "col_idx": [0]})


# ---------------------------------------------------------------------------
# 2. Deterministic chora/run_sweep & chora/analyze_csr (+ CHORAVP1)
# ---------------------------------------------------------------------------


def test_run_sweep_is_bit_identical_and_extracts_minimal_witness(tmp_path: Path) -> None:
    adapter = ChoraSimAdapter(workspace=tmp_path, mode="local")

    # Tight threshold triggers invariant violation and minimal chora.witness-v1 extraction.
    tight = _sample_model(trajectories=64, flock_timeout_ms=6000.0, solver_hold_ms=14200.0)
    r1 = adapter.run_sweep(tight, sampler="monte_carlo")
    r2 = adapter.run_sweep(tight, sampler="monte_carlo")
    assert r1 == r2
    assert r1["schema"] == CHORA_RECEIPT_SCHEMA
    assert r1["status"] == "invariant_violated"
    assert r1["approved"] is False
    assert r1["trajectories_executed"] == 64
    assert r1["violations_count"] > 0
    assert r1["lane"] == "fast"
    assert payload_size(r1) < SPILL_BYTES
    witness = r1["witness"]
    assert witness is not None
    assert witness["schema"] == CHORA_WITNESS_SCHEMA
    assert witness["invariant_id"] == "inv_zero_flock_starvation"
    assert witness["margin"] < 0
    assert len(witness["ordered_events"]) == 3

    # Heavy lane sweep (> 256 trajectories) sets lane="heavy" and records flock_wait_ms > 0.
    heavy = _sample_model(trajectories=512, flock_timeout_ms=500000.0, solver_hold_ms=100.0)
    rh = adapter.run_sweep(heavy, sampler="lhs")
    assert rh["status"] == "verified_envelope"
    assert rh["approved"] is True
    assert rh["lane"] == "heavy"
    assert rh["flock_wait_ms"] > 0
    assert rh["violations_count"] == 0
    assert rh["witness"] is None


def test_analyze_csr_operators_and_choravp1_frame_descriptor(tmp_path: Path) -> None:
    adapter = ChoraSimAdapter(workspace=tmp_path, mode="local")

    for op in ("pagerank", "personalized_pagerank", "wcc", "widest_path", "percolation"):
        csr = _sample_csr(num_nodes=6, operator=op, emit_choravp1=True)
        res1 = adapter.analyze_csr(csr)
        res2 = adapter.analyze_csr(csr)
        assert res1 == res2
        assert res1["schema"] == CHORA_RECEIPT_SCHEMA
        assert res1["status"] == "verified_envelope"
        assert res1["operator"] == op
        assert res1["node_count"] == 6
        assert res1["edge_count"] == 12
        vp1 = res1["choravp1"]
        assert vp1["magic"] == CHORA_VP1_MAGIC
        assert vp1["record_stride_bytes"] == CHORA_VP1_RECORD_STRIDE
        assert vp1["frame_bytes"] == 6 * CHORA_VP1_RECORD_STRIDE
        assert len(vp1["frame_sha256"]) == 64
        assert payload_size(res1) < SPILL_BYTES


# ---------------------------------------------------------------------------
# 3. Automatic < 2,048 Byte Spill Containment (.praxis/artifacts & techne.capture)
# ---------------------------------------------------------------------------


def test_automatic_sub_2048_byte_spill_for_large_sweep_and_csr_outputs(tmp_path: Path) -> None:
    adapter = ChoraSimAdapter(workspace=tmp_path, mode="local", fence=Fence(1))

    # 1. Large sweep with full trajectory table (> 2,048 B) spills to .praxis/artifacts/<sha256>.json.
    large_model = _sample_model(
        trajectories=400,
        flock_timeout_ms=6500.0,
        solver_hold_ms=14200.0,
        outputs=["receipt", "min_violating_witness", "quantiles", "trajectories"],
    )
    res = adapter.run_sweep(large_model, include_trajectories=True)
    assert payload_size(res) < SPILL_BYTES
    assert res["spilled"] is True
    assert res["spill_bytes"] > SPILL_BYTES
    assert res["spill_path"] == f".praxis/artifacts/{res['spill_sha256']}.json"
    assert res["artifact_uri"] == f"artifact://{res['spill_sha256']}"
    assert "quantiles" in res
    assert "witness_summary" in res
    assert "trajectories" not in res  # raw table never enters inline transcript!

    # Validate embedded techne.spill-digest-v1 against shipped schema.
    SPILL_DIGEST_SCHEMA.validate(res["spill_digest"])
    spilled_file = tmp_path / res["spill_path"]
    assert spilled_file.is_file()
    raw = spilled_file.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == res["spill_sha256"]
    full_payload = json.loads(raw.decode("utf-8"))
    assert len(full_payload["trajectories"]) == 400
    assert full_payload["witness"]["schema"] == CHORA_WITNESS_SCHEMA

    # Verify praxis_harness.spill.read_slice reads the spilled artifact cleanly.
    sliced = read_slice(tmp_path, f"{res['artifact_uri']}#lines=1..20")
    assert payload_size(sliced) <= SPILL_BYTES
    assert "praxis_worktree_flock_contention" in sliced["content"] or sliced["total_lines"] > 20

    # 2. Large CSR graph (> 2,048 B) spills automatically to .praxis/artifacts/<sha256>.json.
    big_csr = _sample_csr(num_nodes=80, operator="pagerank", emit_choravp1=True)
    csr_res = adapter.analyze_csr(big_csr)
    assert payload_size(csr_res) < SPILL_BYTES
    assert csr_res["spilled"] is True
    assert csr_res["spill_bytes"] > SPILL_BYTES
    assert csr_res["spill_path"].startswith(".praxis/artifacts/")
    assert csr_res["choravp1"]["magic"] == CHORA_VP1_MAGIC
    assert csr_res["choravp1"]["frame_bytes"] == 80 * CHORA_VP1_RECORD_STRIDE
    assert (tmp_path / csr_res["spill_path"]).is_file()

    # 3. Custom techne.capture spill directory also works seamlessly.
    capture_adapter = ChoraSimAdapter(
        workspace=tmp_path,
        mode="local",
        spill_dir=".techne/capture/spills",
        fence=Fence(1),
    )
    cap_res = capture_adapter.analyze_csr(big_csr)
    assert payload_size(cap_res) < SPILL_BYTES
    assert cap_res["spilled"] is True
    assert cap_res["spill_path"].startswith(".techne/capture/spills/")
    assert (tmp_path / cap_res["spill_path"]).is_file()


# ---------------------------------------------------------------------------
# 4. Zero-Content ADR-0014 Trace Propagation & Live HTTP :8200 Transport
# ---------------------------------------------------------------------------


def test_zero_content_telemetry_and_w3c_traceparent_propagation_over_http(tmp_path: Path) -> None:
    # Verify canonical Chora keys & forbidden raw-content keys in ADR-0014 schema.
    assert {"aristoteles.chora.lane", "aristoteles.oikos.flock_wait_ms"} <= CANONICAL_ATTRIBUTE_KEYS
    forbidden = {
        "aristoteles.chora.raw_model",
        "aristoteles.chora.raw_trajectory",
        "aristoteles.chora.raw_csr_payload",
        "aristoteles.chora.trajectory_table",
    }
    assert forbidden <= FORBIDDEN_CONTENT_KEYS
    for key in sorted(forbidden):
        with pytest.raises(TelemetryInvariantError) as exc:
            validate_attribute(key, "raw_secret_payload")
        assert exc.value.code == "obs_inv_01_forbidden_content_attribute"

    cleaned, dropped = scrub_span_attributes({
        "aristoteles.chora.lane": "heavy",
        "aristoteles.oikos.flock_wait_ms": 42,
        "aristoteles.chora.raw_model": "SECRET_MODEL_TEXT",
        "aristoteles.chora.trajectory_table": "[1, 2, 3]",
    })
    assert dropped == 2
    assert cleaned["aristoteles.chora.lane"] == "heavy"
    assert cleaned["aristoteles.oikos.flock_wait_ms"] == 42
    assert cleaned["aristoteles.oikos.otlp_schema_violation_count"] == 2

    # Start a real in-process HTTP Chora server using _NoSignalServer and capture raw JSON-RPC requests.
    captured_rpc: list[dict[str, Any]] = []
    captured_headers: list[dict[str, str]] = []
    server_adapter = ChoraSimAdapter(workspace=tmp_path / "server_ws", mode="local")
    mcp_app = build_chora_mcp_server(server_adapter, stateless_http=True).streamable_http_app()

    async def capturing_asgi(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope.get("method") == "POST":
            hdrs = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
            captured_headers.append(hdrs)
            chunks = bytearray()
            while True:
                msg = await receive()
                if msg["type"] == "http.disconnect":
                    break
                chunks.extend(msg.get("body", b""))
                if not msg.get("more_body", False):
                    break
            raw_body = bytes(chunks)
            with contextlib.suppress(ValueError):
                parsed = json.loads(raw_body)
                if isinstance(parsed, dict) and parsed.get("method") == "tools/call":
                    captured_rpc.append(parsed)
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

    secret_model_sentinel = "RAW_MODEL_SENTINEL_NEVER_LOG_98765"
    forwarded_otlp: list[dict[str, Any]] = []
    traces_path = tmp_path / "client_traces.parquet"
    root_ctx = W3CTraceContext.new_root(tracestate="aristoteles=chora")
    recorder = TelemetryRecorder(
        process_id="proc_adr0017_http",
        node_id="sim_node",
        attempt_id=1,
        profile="sim-system",
        phase="sim",
        custody_class="public_reference",
        traces_path=traces_path,
        otlp_endpoint="http://127.0.0.1:4318",
        otlp_sender=lambda url, payload: forwarded_otlp.append({"url": url, "payload": payload}),
        root_context=root_ctx,
    )

    async def run_client_against_http() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        uv = _NoSignalServer(uvicorn.Config(capturing_asgi, host="127.0.0.1", port=0, log_level="error"))
        task = asyncio.create_task(uv.serve())
        while not uv.started:
            await asyncio.sleep(0.01)
        port = uv.servers[0].sockets[0].getsockname()[1]
        try:
            client_adapter = ChoraSimAdapter(
                workspace=tmp_path / "client_ws",
                endpoint=f"http://127.0.0.1:{port}",
                mode="http",
                fallback_local=False,
                telemetry=recorder,
            )

            def _call_all() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
                with trace_context_scope(root_ctx):
                    m = _sample_model(trajectories=300, secret_tag=f"_{secret_model_sentinel}")
                    v_res = client_adapter.validate_model(m)
                    s_res = client_adapter.run_sweep(m, include_trajectories=True)
                    c_res = client_adapter.analyze_csr(_sample_csr(num_nodes=64))
                    return v_res, s_res, c_res

            return await asyncio.to_thread(_call_all)
        finally:
            uv.should_exit = True
            await task

    v_res, s_res, c_res = asyncio.run(run_client_against_http())
    assert v_res["status"] == "verified_envelope"
    assert s_res["lane"] == "heavy" and payload_size(s_res) < SPILL_BYTES
    assert c_res["choravp1"]["magic"] == CHORA_VP1_MAGIC and payload_size(c_res) < SPILL_BYTES

    # Verify outbound HTTP JSON-RPC carried W3C _meta.traceparent & tracestate + HTTP traceparent header.
    assert len(captured_rpc) == 3
    sent_tps = {rpc["params"]["_meta"]["traceparent"] for rpc in captured_rpc}
    assert all(rpc["params"]["_meta"]["tracestate"] == "aristoteles=chora" for rpc in captured_rpc)
    assert all(W3CTraceContext.parse_traceparent(tp) is not None for tp in sent_tps)
    assert all(W3CTraceContext.parse_traceparent(tp).trace_id == root_ctx.trace_id for tp in sent_tps)  # type: ignore[union-attr]
    assert sent_tps <= {h.get("traceparent", "") for h in captured_headers}

    # Flush traces.parquet (0600) and verify zero raw payload bytes + exact Chora telemetry attributes.
    recorder.flush()
    raw_pq = _assert_parquet_0600(traces_path)
    assert secret_model_sentinel.encode("utf-8") not in raw_pq
    assert b"praxis_worktree_flock_contention" not in raw_pq
    assert b"poisson_rate" not in raw_pq
    assert len(forwarded_otlp) == 1
    assert secret_model_sentinel not in json.dumps(forwarded_otlp)

    rows = read_traces_parquet(traces_path)
    assert len(rows) == 3
    by_name = {r["name"]: r for r in rows}
    assert set(by_name) == {
        "tools/call chora/validate_model",
        "tools/call chora/run_sweep",
        "tools/call chora/analyze_csr",
    }
    assert {r["traceparent"] for r in rows} == sent_tps
    val_attrs = json.loads(by_name["tools/call chora/validate_model"]["attributes_json"])
    sweep_attrs = json.loads(by_name["tools/call chora/run_sweep"]["attributes_json"])
    assert val_attrs["aristoteles.chora.lane"] == "fast"
    assert val_attrs["aristoteles.oikos.flock_wait_ms"] == 0
    assert sweep_attrs["aristoteles.chora.lane"] == "heavy"
    assert sweep_attrs["aristoteles.oikos.flock_wait_ms"] > 0


# ---------------------------------------------------------------------------
# 5. End-to-End AgentExecutor + PrefixGuard (>= 0.85) + Fixture & Profile Wiring
# ---------------------------------------------------------------------------


def test_prefix_guard_preservation_and_fixture_profile_wiring_e2e(tmp_path: Path) -> None:
    # 1. Verify tests/fixtures/suite_mcp.py registers all 3 tools under TOOLS["chora"].
    suite_src = (ROOT / "tests" / "fixtures" / "suite_mcp.py").read_text()
    for tool_short in ("validate_model", "run_sweep", "analyze_csr"):
        assert tool_short in suite_src

    # 2. Verify sim-system & systems-modeler profiles declare the 3 scopes and lint cleanly.
    for pname in ("sim-system", "systems-modeler"):
        path = PROFILES_DIR / f"{pname}.toml"
        PLAYBOOK_SCHEMA.validate(tomllib.loads(path.read_text()))
        assert lint([path])[0]["ok"]
        prof = load_profile(path)
        assert set(CHORA_TOOL_REGISTRY) <= set(prof.scopes)

    # 3. End-to-end AgentExecutor run with sim-system profile over live HTTP MCP (_NoSignalServer).
    ws_root = tmp_path / "ws"
    workspaces = LocalWorkspaces(ws_root)
    handle = workspaces.create("proc_adr0017_e2e")
    ws_path = workspaces.path_for(handle, "proc_adr0017_e2e")

    chora_adapter = ChoraSimAdapter(workspace=ws_path, mode="local")
    mcp_app = build_chora_mcp_server(chora_adapter, stateless_http=True).streamable_http_app()

    captured_rpc: list[dict[str, Any]] = []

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
            with contextlib.suppress(ValueError):
                parsed = json.loads(raw_body)
                if isinstance(parsed, dict) and parsed.get("method") == "tools/call":
                    captured_rpc.append(parsed)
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

    secret_tag = "NEVER_LEAK_E2E_MODEL_PAYLOAD"
    model_spec = _sample_model(
        trajectories=320,
        flock_timeout_ms=6500.0,
        solver_hold_ms=14200.0,
        outputs=["receipt", "min_violating_witness", "quantiles", "trajectories"],
        secret_tag=f"_{secret_tag}",
    )
    csr_spec = _sample_csr(num_nodes=72, operator="pagerank", emit_choravp1=True)
    final_result = {
        "model": "praxis_worktree_flock_contention",
        "runs": 320,
        "failed": 12,
        "tipping_point": "flock_timeout_ms=6500.0",
        "card": "",
        "assumptions": ["chora.model-v1 strict provenance"],
    }

    guard = PrefixGuard()
    seen_heads: set[bytes] = set()

    class PrefixCheckedModel(ScriptedModel):
        async def complete(self, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]]) -> ModelTurn:
            assert len(tools) == len(TOOL_SCHEMAS) - 1  # recon depth removes delegate_subprocess
            head = {"system": system, "tools": tools}
            seen_heads.add(canonical_prefix(head))
            guard.check(head, messages)
            return await super().complete(system, tools, messages)

    scripted = PrefixCheckedModel([
        ModelTurn(
            tool_calls=(
                ToolCall("t1", "invoke_capability", {
                    "server": "chora", "tool": "validate_model", "arguments": {"model": model_spec},
                }),
            ),
            usage={"input_tokens": 200, "output_tokens": 30, "cache_read_input_tokens": 1800},
        ),
        ModelTurn(
            tool_calls=(
                ToolCall("t2", "invoke_capability", {
                    "server": "chora",
                    "tool": "run_sweep",
                    "arguments": {"model": model_spec, "include_trajectories": True},
                }),
            ),
            usage={"input_tokens": 120, "output_tokens": 30, "cache_read_input_tokens": 2400},
        ),
        ModelTurn(
            tool_calls=(
                ToolCall("t3", "invoke_capability", {
                    "server": "chora", "tool": "analyze_csr", "arguments": {"csr": csr_spec},
                }),
            ),
            usage={"input_tokens": 120, "output_tokens": 30, "cache_read_input_tokens": 2700},
        ),
        ModelTurn(
            text=json.dumps(final_result),
            usage={"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 3000},
        ),
    ])

    async def run_e2e() -> Any:
        uv = _NoSignalServer(uvicorn.Config(capturing_asgi, host="127.0.0.1", port=0, log_level="error"))
        task = asyncio.create_task(uv.serve())
        while not uv.started:
            await asyncio.sleep(0.01)
        port = uv.servers[0].sockets[0].getsockname()[1]

        profile = PROFILES.profiles["sim-system"]
        executor = AgentExecutor(
            workspaces,
            Fence(1),
            lambda _req: scripted,
            max_turns=12,
            sandbox_for=lambda _req, _p: _NoopSandbox(),  # type: ignore[arg-type,return-value]
            connectors={"chora": Connector("chora", "http", url=f"http://127.0.0.1:{port}/mcp")},
            profiles=PROFILES,
            unreviewed=True,
            prices={"PrefixCheckedModel": Price(input=1.0, output=1.0)},
            custody_class="public_reference",
        )
        spec = ProcessSpec(
            "ADR-0017 techne.sim E2E",
            "harness",
            inputs={"model": "flock_contention.chora.json"},
            metadata={"harness": {"profile": "sim-system", "depth": "recon"}},
        )
        req = ExecutionRequest(
            "proc_adr0017_e2e",
            "att_adr0017",
            spec,
            handle.workspace_id,
            ws_path,
            authority_json=json.dumps(profile.capabilities()),
        )
        try:
            ctrl = await executor.start(req)
            assert ctrl.applied, ctrl.reason
            return await executor.collect_result("att_adr0017")
        finally:
            uv.should_exit = True
            await task

    outcome = asyncio.run(run_e2e())
    assert outcome.status == OutcomeStatus.COMPLETED
    assert json.loads(outcome.stdout) == final_result

    # 1. PrefixGuard froze 1 byte-identical head across all turns.
    assert len(seen_heads) == 1
    assert guard.prefix_sha256 is not None

    # 2. All 3 tool replies stayed strictly < 2,048 bytes in transcript; sweep & CSR spilled to .praxis/artifacts/.
    tool_replies = [
        json.loads(m["content"])
        for m in scripted.calls[-1]
        if m["role"] == "tool" and m["name"] == "invoke_capability"
    ]
    assert len(tool_replies) == 3
    for reply in tool_replies:
        assert payload_size(reply) < SPILL_BYTES
    assert tool_replies[0]["status"] == "verified_envelope"
    assert tool_replies[1]["spilled"] is True
    assert tool_replies[1]["spill_bytes"] > SPILL_BYTES
    assert (ws_path / tool_replies[1]["spill_path"]).is_file()
    assert tool_replies[2]["spilled"] is True
    assert tool_replies[2]["choravp1"]["magic"] == CHORA_VP1_MAGIC
    assert (ws_path / tool_replies[2]["spill_path"]).is_file()

    # 3. W3C _meta.traceparent propagated to all 3 outbound MCP tools/call frames.
    assert len(captured_rpc) == 3
    assert all(W3CTraceContext.parse_traceparent(rpc["params"]["_meta"]["traceparent"]) is not None for rpc in captured_rpc)

    # 4. Zero-content traces.parquet (0600), scorecard PASS, prefix_cache_hit_ratio >= 0.85, Chora & Oikos tags present.
    traces_path = ws_path / TELEMETRY_DIR / "traces.parquet"
    raw_pq = _assert_parquet_0600(traces_path)
    assert secret_tag.encode("utf-8") not in raw_pq
    assert b"poisson_rate" not in raw_pq

    rows = read_traces_parquet(traces_path)
    scorecard = evaluate_trajectory(rows)
    assert scorecard.verdict == "PASS", scorecard.to_dict()
    assert scorecard.prefix_cache_hit_ratio >= 0.85
    assert scorecard.total_spill_bytes > SPILL_BYTES
    assert scorecard.heavy_flock_wait_seconds > 0.0
    assert scorecard.scrubber_redactions == 0
    assert scorecard.otlp_schema_violation_count == 0

    mcp_by_name = {r["name"]: json.loads(r["attributes_json"]) for r in rows if r["mcp_tool_outcome"] is not None}
    assert mcp_by_name["tools/call chora/validate_model"]["aristoteles.chora.lane"] == "fast"
    assert mcp_by_name["tools/call chora/run_sweep"]["aristoteles.chora.lane"] == "heavy"
    assert mcp_by_name["tools/call chora/run_sweep"]["aristoteles.oikos.flock_wait_ms"] > 0
    assert mcp_by_name["tools/call chora/analyze_csr"]["aristoteles.chora.lane"] == "fast"
