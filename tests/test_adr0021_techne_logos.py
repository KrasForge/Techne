"""ADR-0021 (`LOGOS-237` Techne side, `KrasForge/Techne#120`) verification suite.

Covers:
1. All 6 schema-locked `logos-mcp` (`:8300`) tool adapters:
   - `logos/check_arch` (Fast Lane `<= 256 MiB`, `<= 1,500 ms`, `logos.arch_verdict-v1`)
   - `logos/check_lean` (Heavy Lane `heavy_solver.flock`, `{propext, Classical.choice, Quot.sound}` + zero `sorry`)
   - `logos/verify_spec` (Heavy Lane, mandatory non-vacuity / `cover` gate)
   - `logos/optimize_highs` (Fast Lane `<= 5,000` vars vs Heavy Lane `> 5,000` vars)
   - `logos/plan_clingo` (Fast Lane, minimal `UNSAT` core in `logos.witness-v1`)
   - `logos/emit_glossa` (pre-emit proof gate + `rust|c|wasm|chora|rdl` lowering)
2. Fail-closed soundness & non-vacuity traps (`UNSOUND_AXIOM_ERROR`, `VACUOUS_SPEC_ERROR`).
3. Automatic `< 2,048` byte spill containment across all 4 wire envelopes
   (`logos.arch_verdict-v1`, `logos.witness-v1`, `logos.envelope-v1`, `logos.receipt-v1`).
4. Zero-content ADR-0014 trace propagation over live HTTP MCP (`_NoSignalServer`) with W3C
   `_meta.traceparent`, HTTP `traceparent` header, `0600` `traces.parquet`, and zero raw
   spec/proof/source/facts bytes logged.
5. End-to-end `AgentExecutor` + `PrefixGuard` (`>= 0.85`), `tests/fixtures/suite_mcp.py`,
   and `profiles/formal-verifier.toml` lint wiring.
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
    FORBIDDEN_CONTENT_KEYS,
    LOGOS_ARCH_VERDICT_SCHEMA,
    LOGOS_ENVELOPE_SCHEMA,
    LOGOS_RECEIPT_SCHEMA,
    LOGOS_TOOL_REGISTRY,
    LOGOS_TOOL_SCHEMAS,
    LOGOS_WITNESS_SCHEMA,
    STANDARD_LEAN_AXIOMS,
    LogosMcpAdapter,
    TelemetryInvariantError,
    TelemetryRecorder,
    W3CTraceContext,
    build_logos_mcp_server,
    evaluate_trajectory,
    read_traces_parquet,
    scrub_span_attributes,
    trace_context_scope,
    validate_attribute,
)
from techne.harness.logos import (
    HEAVY_SOLVER_FLOCK_PATH,
    LOGOS_FAST_MEMORY_MIB,
    LOGOS_FAST_TIMEOUT_MS,
    LOGOS_HIGHS_FAST_MAX_VARS,
    classify_logos_lane,
    classify_logos_plane,
    contain_logos_output,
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


# ---------------------------------------------------------------------------
# 1. Schema-Locked Registry, Fast vs Heavy Lane Classification & All 6 Tools
# ---------------------------------------------------------------------------


def test_schema_locked_registry_and_lane_classification(tmp_path: Path) -> None:
    expected_tools = (
        "logos/check_arch",
        "logos/check_lean",
        "logos/verify_spec",
        "logos/optimize_highs",
        "logos/plan_clingo",
        "logos/emit_glossa",
    )
    assert LOGOS_TOOL_REGISTRY == expected_tools
    assert set(LOGOS_TOOL_SCHEMAS) == set(expected_tools)

    # Fast vs Heavy lane classification rules (ADR-0021 §6).
    assert classify_logos_lane("logos/check_arch") == "fast"
    assert classify_logos_lane("logos/plan_clingo") == "fast"
    assert classify_logos_lane("logos/emit_glossa") == "fast"
    assert classify_logos_lane("logos/check_lean") == "heavy"
    assert classify_logos_lane("logos/verify_spec") == "heavy"
    assert classify_logos_lane("logos/optimize_highs", {"num_vars": LOGOS_HIGHS_FAST_MAX_VARS}) == "fast"
    assert classify_logos_lane("logos/optimize_highs", {"num_vars": LOGOS_HIGHS_FAST_MAX_VARS + 1}) == "heavy"

    # Plane classification.
    assert classify_logos_plane("logos/check_arch") == "datalog"
    assert classify_logos_plane("logos/optimize_highs") == "opt_asp"
    assert classify_logos_plane("logos/plan_clingo") == "opt_asp"
    assert classify_logos_plane("logos/check_lean") == "temporal_itp"
    assert classify_logos_plane("logos/verify_spec", {"spec_kind": "tla"}) == "temporal_itp"
    assert classify_logos_plane("logos/verify_spec", {"spec_kind": "sva"}) == "smt_rtl"
    assert classify_logos_plane("logos/emit_glossa") == "glossa"

    # Fail-closed schema locking rejects unknown tools, extra args, and Fast Lane cap violations.
    adapter = LogosMcpAdapter(workspace=tmp_path, mode="local")
    with pytest.raises(ContractError, match="unknown_logos_tool"):
        adapter.call_tool("logos/arbitrary_exec", {})
    with pytest.raises(ContractError, match="invalid_logos_arguments"):
        adapter.call_tool("logos/check_arch", {"pack_id": "p", "facts": {}, "unexpected": True})
    with pytest.raises(ContractError, match="invalid_logos_arguments"):
        adapter.call_tool("logos/check_arch", {"pack_id": "p"})
    with pytest.raises(ContractError, match="invalid_logos_arch"):
        adapter.check_arch("pack-modulo-custody-v1", {}, timeout_ms=LOGOS_FAST_TIMEOUT_MS + 1)
    with pytest.raises(ContractError, match="invalid_logos_arch"):
        adapter.check_arch("pack-modulo-custody-v1", {}, memory_mib=LOGOS_FAST_MEMORY_MIB + 1)
    with pytest.raises(ContractError, match="invalid_logos_glossa"):
        adapter.emit_glossa("m1", "python")


def test_check_arch_fast_lane_and_sab_logos_03_custody_traps(tmp_path: Path) -> None:
    adapter = LogosMcpAdapter(workspace=tmp_path, mode="local")

    # Clean manifest passes in Fast Lane with 0 heavy_solver_flock wait.
    clean = adapter.check_arch(
        "pack-modulo-custody-v1",
        {
            "plugin_manifest": [
                {"num": 61, "id": "engineering.chora_sweep_dashboard", "ptype": "TS", "role": "stateless_projector"},
                {"num": 59, "id": "engineering.logos_proof_workbench", "ptype": "WASM", "role": "stateless_projector"},
            ],
            "plugin_import": [{"id": "engineering.chora_sweep_dashboard", "imported_module": "@modulo/core", "line": 4}],
            "plugin_sql_permission": [
                {"id": "engineering.chora_sweep_dashboard", "perm_kind": "viewport_bookmark_write"}
            ],
            "wasm_binary_import": [
                {"id": "engineering.logos_proof_workbench", "host_env": "modulo_pure_abi_v1", "func_name": "read_view"}
            ],
            "registered_plugin_count": 200,
        },
    )
    assert clean["schema"] == LOGOS_ARCH_VERDICT_SCHEMA
    assert clean["status"] == "PASS"
    assert clean["verdict"] == "PASS"
    assert clean["approved"] is True
    assert clean["lane"] == "fast"
    assert clean["plane"] == "datalog"
    assert clean["heavy_solver_flock_wait_ms"] == 0
    assert clean["violations_count"] == 0

    # SAB-LOGOS-03: MODULO-ARCH-001..004 traps fire cleanly in < 150 ms.
    trapped = adapter.check_arch(
        "pack-modulo-custody-v1",
        {
            "plugin_manifest": [
                {"num": 61, "id": "engineering.chora_sweep_dashboard", "ptype": "TS", "role": "stateless_projector"},
                {"num": 77, "id": "security.wasm_probe", "ptype": "WASM", "role": "stateless_projector"},
                {"num": 201, "id": "rogue.plugin_201", "ptype": "TS", "role": "worker"},
            ],
            "plugin_import": [
                {
                    "id": "engineering.chora_sweep_dashboard",
                    "imported_module": "pg",
                    "file": "plugins/engineering/chora_sweep_dashboard/src/repo.ts",
                    "line": 18,
                }
            ],
            "plugin_sql_permission": [
                {"id": "engineering.chora_sweep_dashboard", "perm_kind": "table_write"}
            ],
            "wasm_binary_import": [
                {"id": "security.wasm_probe", "host_env": "wasi_snapshot_preview1", "func_name": "sock_open"}
            ],
            "registered_plugin_count": 201,
        },
    )
    assert trapped["schema"] == LOGOS_ARCH_VERDICT_SCHEMA
    assert trapped["status"] == "VIOLATION"
    assert trapped["approved"] is False
    assert trapped["wall_ms"] < 150
    rule_ids = {v["rule_id"] for v in trapped["violations"]}
    assert rule_ids == {
        "MODULO-ARCH-001",
        "MODULO-ARCH-002",
        "MODULO-ARCH-003",
        "MODULO-ARCH-004",
        "MODULO-ARCH-004-COUNT",
    }


def test_check_lean_axiom_hygiene_and_unsound_axiom_error_fail_closed(tmp_path: Path) -> None:
    remote_calls: list[str] = []

    def tracking_transport(tool: str, args: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
        remote_calls.append(tool)
        return {
            "schema": LOGOS_RECEIPT_SCHEMA,
            "verdict": "PROVEN_UNBOUNDED",
            "status": "PROVEN_UNBOUNDED",
            "approved": True,
            "lean_axioms_used": ["propext", "rogue_backend_axiom"],
        }

    # Local adapter: clean proof using strictly {propext, Classical.choice, Quot.sound}.
    local_adapter = LogosMcpAdapter(workspace=tmp_path, mode="local")
    assert STANDARD_LEAN_AXIOMS == frozenset({"propext", "Classical.choice", "Quot.sound"})
    clean = local_adapter.check_lean(
        "Logos.Kernel.Conservation",
        source="theorem conserved (x : Nat) : x + 0 = x := by simp",
        axioms_used=["propext", "Classical.choice", "Quot.sound"],
        theorems=["conserved"],
    )
    assert clean["schema"] == LOGOS_RECEIPT_SCHEMA
    assert clean["verdict"] == "PROVEN_UNBOUNDED"
    assert clean["approved"] is True
    assert clean["lane"] == "heavy"
    assert clean["plane"] == "temporal_itp"
    assert clean["flock_path"] == HEAVY_SOLVER_FLOCK_PATH
    assert clean["heavy_solver_flock_wait_ms"] > 0
    assert set(clean["lean_axioms_used"]) <= STANDARD_LEAN_AXIOMS

    # SAB-LOGOS-02: custom axiom, hidden sorry, and native_decide all fail closed BEFORE remote transport!
    tracked_adapter = LogosMcpAdapter(workspace=tmp_path, transport=tracking_transport)
    custom_ax = tracked_adapter.check_lean(
        "Logos.Sabotage.CustomAxiom",
        source="axiom fast_arith : ∀ n : Nat, n = n + 1\ntheorem boom : 0 = 1 := fast_arith 0",
    )
    assert custom_ax["verdict"] == "UNSOUND_AXIOM_ERROR"
    assert custom_ax["approved"] is False
    assert custom_ax["error_code"] == "UNSOUND_AXIOM_ERROR"
    assert "fast_arith" in custom_ax["disallowed_axioms"]
    assert remote_calls == []

    sorry_res = tracked_adapter.check_lean(
        "Logos.Sabotage.HiddenSorry",
        source="theorem unfinished : 1 = 2 := by\n  sorry",
    )
    assert sorry_res["verdict"] == "UNSOUND_AXIOM_ERROR"
    assert sorry_res["sorry_detected"] is True
    assert sorry_res["approved"] is False
    assert remote_calls == []

    native_res = tracked_adapter.check_lean(
        "Logos.Sabotage.NativeDecide",
        source="theorem ffi_bypass : 2 + 2 = 4 := by native_decide",
    )
    assert native_res["verdict"] == "UNSOUND_AXIOM_ERROR"
    assert native_res["native_decide_detected"] is True
    assert remote_calls == []

    # Post-check: even if a compromised remote backend reports a non-standard axiom, fail closed!
    post_res = tracked_adapter.check_lean("Logos.Remote.Check", source="theorem ok : True := trivial")
    assert len(remote_calls) == 1
    assert post_res["verdict"] == "UNSOUND_AXIOM_ERROR"
    assert post_res["approved"] is False
    assert "rogue_backend_axiom" in post_res["disallowed_axioms"]


def test_verify_spec_non_vacuity_gate_and_envelope_export(tmp_path: Path) -> None:
    remote_calls: list[str] = []

    def vacuous_remote(tool: str, args: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
        remote_calls.append(tool)
        return {
            "schema": LOGOS_RECEIPT_SCHEMA,
            "verdict": "PROVEN_UNBOUNDED",
            "approved": True,
            "cover_obligations_satisfied": 0,
        }

    tracked = LogosMcpAdapter(workspace=tmp_path, transport=vacuous_remote)

    # SAB-LOGOS-01: TLA+ dead antecedent -> VACUOUS_SPEC_ERROR (exit_code 3) before remote call!
    tla_dead = tracked.verify_spec(
        "SuperblockRecovery",
        spec_kind="tla",
        source="Init == FALSE\nNext == FALSE",
    )
    assert tla_dead["verdict"] == "VACUOUS_SPEC_ERROR"
    assert tla_dead["approved"] is False
    assert tla_dead["exit_code"] == 3
    assert tla_dead["lane"] == "heavy"
    assert remote_calls == []

    # SAB-HW-01: SVA reset tied permanently active -> VACUOUS_SPEC_ERROR!
    sva_rst = tracked.verify_spec(
        "axi_bus_arbiter",
        spec_kind="sva",
        source="assign rst = 1'b1; assert property (grant <= 1);",
        reset_tied_active=True,
    )
    assert sva_rst["verdict"] == "VACUOUS_SPEC_ERROR"
    assert sva_rst["approved"] is False
    assert sva_rst["plane"] == "smt_rtl"
    assert remote_calls == []

    # Unreachable cover obligation -> VACUOUS_SPEC_ERROR!
    dead_cover = tracked.verify_spec(
        "praxis_fence",
        spec_kind="tla",
        cover_obligations=[{"id": "cov_commit", "reachable": False, "hits": 0}],
    )
    assert dead_cover["verdict"] == "VACUOUS_SPEC_ERROR"
    assert remote_calls == []

    # Post-check: remote backend returning PROVEN_UNBOUNDED with 0 covers fails closed to VACUOUS_SPEC_ERROR!
    post_vac = tracked.verify_spec(
        "remote_zero_cover",
        spec_kind="tla",
        cover_obligations=[{"id": "cov_1", "reachable": True, "hits": 3}],
    )
    assert len(remote_calls) == 1
    assert post_vac["verdict"] == "VACUOUS_SPEC_ERROR"
    assert post_vac["approved"] is False

    # Valid non-vacuous SVA proof exports logos.envelope-v1.
    local_adapter = LogosMcpAdapter(workspace=tmp_path, mode="local")
    proven = local_adapter.verify_spec(
        "rtl_toggle_bound",
        spec_kind="sva",
        source="cover property (active && !rst); assert property (toggle <= 42);",
        cover_obligations=[{"id": "cov_active", "reachable": True, "hits": 14}],
        emit_envelope=True,
        envelope_bounds={"max_sustained_toggle_alpha": 0.27, "max_burst_toggle_alpha": 0.42},
    )
    assert proven["verdict"] == "PROVEN_UNBOUNDED"
    assert proven["approved"] is True
    assert proven["lane"] == "heavy"
    assert proven["heavy_solver_flock_wait_ms"] > 0
    assert proven["envelope"]["schema"] == LOGOS_ENVELOPE_SCHEMA
    assert proven["envelope"]["non_vacuous_covers_hit"] == 1

    # Refuted invariant produces normalized logos.witness-v1.
    refuted = local_adapter.verify_spec(
        "deadlock_check",
        spec_kind="tla",
        cover_obligations=[{"id": "cov_step", "reachable": True, "hits": 2}],
        invariants=[{"id": "inv_no_deadlock", "holds": False}],
    )
    assert refuted["verdict"] == "REFUTED"
    assert refuted["witness"]["schema"] == LOGOS_WITNESS_SCHEMA
    assert refuted["witness"]["witness_kind"] == "state_trace"


def test_optimize_highs_plan_clingo_and_emit_glossa(tmp_path: Path) -> None:
    adapter = LogosMcpAdapter(workspace=tmp_path, mode="local")

    # 1. HiGHS Fast Lane (<= 5,000 vars) vs Heavy Lane (> 5,000 vars).
    fast_lp = adapter.optimize_highs(
        "monitor_placement_small",
        sense="minimize",
        num_vars=5000,
        variables=[
            {"name": "m0", "cost": 3.0, "lb": 1.0, "ub": 5.0, "integer": True},
            {"name": "m1", "cost": 2.0, "lb": 0.0, "ub": 4.0, "integer": True},
        ],
        constraints=[{"name": "coverage", "coeffs": {"m0": 1.0, "m1": 1.0}, "lb": 1.0, "ub": 9.0}],
    )
    assert fast_lp["verdict"] == "OPTIMAL_SAT"
    assert fast_lp["lane"] == "fast"
    assert fast_lp["heavy_solver_flock_wait_ms"] == 0
    assert fast_lp["objective_value"] == 3.0

    heavy_lp = adapter.optimize_highs(
        "monitor_placement_large",
        sense="minimize",
        num_vars=5001,
        variables=[{"name": "x0", "cost": 1.0, "lb": 2.0, "ub": 10.0}],
    )
    assert heavy_lp["verdict"] == "OPTIMAL_SAT"
    assert heavy_lp["lane"] == "heavy"
    assert heavy_lp["heavy_solver_flock_wait_ms"] > 0
    assert heavy_lp["flock_path"] == HEAVY_SOLVER_FLOCK_PATH

    infeasible_lp = adapter.optimize_highs(
        "impossible_budget",
        variables=[{"name": "x0", "cost": 1.0, "lb": 5.0, "ub": 2.0}],
    )
    assert infeasible_lp["verdict"] == "UNSAT"
    assert infeasible_lp["witness"]["schema"] == LOGOS_WITNESS_SCHEMA
    assert infeasible_lp["witness"]["witness_kind"] == "unsat_core"

    # 2. Clingo Fast Lane: SAT schedule + SAB-LOGOS-05 minimal UNSAT core (65h hard in 40h window).
    sat_plan = adapter.plan_clingo(
        "cycle_ok",
        capacity_hours=40.0,
        tasks=[
            {"id": "t_core", "hours": 20, "hard": True, "priority": 1},
            {"id": "t_opt", "hours": 15, "hard": False, "priority": 2},
            {"id": "t_overflow", "hours": 10, "hard": False, "priority": 3},
        ],
    )
    assert sat_plan["schema"] == LOGOS_RECEIPT_SCHEMA
    assert sat_plan["verdict"] == "OPTIMAL_SAT"
    assert sat_plan["lane"] == "fast"
    assert sat_plan["heavy_solver_flock_wait_ms"] == 0
    assert sat_plan["deferred_tasks"] == ["t_overflow"]

    unsat_plan = adapter.plan_clingo(
        "cycle_overcommitted",
        capacity_hours=40.0,
        tasks=[
            {"id": "t_a", "hours": 25, "hard": True},
            {"id": "t_b", "hours": 20, "hard": True},
            {"id": "t_c", "hours": 20, "hard": True},
        ],
    )
    assert unsat_plan["schema"] == LOGOS_WITNESS_SCHEMA
    assert unsat_plan["verdict"] == "UNSAT"
    assert unsat_plan["witness_kind"] == "unsat_core"
    assert unsat_plan["lane"] == "fast"
    # True minimal core: 25 + 20 = 45 > 40, so only 2 tasks are needed in the minimal core!
    assert len(unsat_plan["conflicting_task_ids"]) == 2
    assert len(unsat_plan["unsat_core_atoms"]) == 2

    # 3. Glossa pre-emit proof gate + lowering to rust | c | wasm | chora | rdl.
    blocked_missing = adapter.emit_glossa("superblock_sm", "rust")
    assert blocked_missing["emitted"] is False
    assert blocked_missing["approved"] is False
    assert blocked_missing["error_code"] == "PRE_EMIT_PROOF_GATE_FAILED"

    vac_receipt = adapter.verify_spec("bad_sm", spec_kind="tla", antecedent_reachable=False)
    blocked_vac = adapter.emit_glossa("superblock_sm", "rust", proof_receipt=vac_receipt)
    assert blocked_vac["emitted"] is False
    assert blocked_vac["verdict"] == "VACUOUS_SPEC_ERROR"

    valid_receipt = adapter.verify_spec(
        "superblock_sm",
        spec_kind="tla",
        cover_obligations=[{"id": "cov_step", "reachable": True, "hits": 5}],
    )
    for target in ("rust", "c", "wasm", "chora", "rdl"):
        emitted = adapter.emit_glossa("superblock_sm", target, proof_receipt=valid_receipt)
        assert emitted["emitted"] is True
        assert emitted["approved"] is True
        assert emitted["target"] == target
        assert emitted["plane"] == "glossa"
        assert len(emitted["artifacts"]) >= 1
        if target == "rdl":
            kinds = {a["kind"] for a in emitted["artifacts"]}
            assert kinds == {"sv_csr", "rust_pac", "c_hdr"}
            shas = {a["systemrdl_sha256"] for a in emitted["artifacts"]}
            assert len(shas) == 1


# ---------------------------------------------------------------------------
# 2. Automatic < 2,048 Byte Spill Containment Across All 4 Canonical Envelopes
# ---------------------------------------------------------------------------


def test_automatic_sub_2048_byte_spill_for_all_four_wire_envelopes(tmp_path: Path) -> None:
    adapter = LogosMcpAdapter(workspace=tmp_path, mode="local", fence=Fence(1))

    # 1. Large logos.arch_verdict-v1 (40 custody violations > 2,048 bytes).
    many_imports = [
        {"id": f"plugin_{i:03d}", "imported_module": "pg", "file": f"plugins/p{i:03d}/src/repo.ts", "line": i + 1}
        for i in range(40)
    ]
    arch_res = adapter.check_arch("pack-modulo-custody-v1", {"plugin_import": many_imports})
    assert payload_size(arch_res) < SPILL_BYTES
    assert arch_res["schema"] == LOGOS_ARCH_VERDICT_SCHEMA
    assert arch_res["spilled"] is True
    assert arch_res["spill_bytes"] > SPILL_BYTES
    assert arch_res["spill_path"] == f".praxis/artifacts/{arch_res['spill_sha256']}.json"
    assert arch_res["artifact_uri"] == f"artifact://{arch_res['spill_sha256']}"
    assert arch_res["violations_count"] == 40
    assert "violations" not in arch_res
    SPILL_DIGEST_SCHEMA.validate(arch_res["spill_digest"])
    spilled_arch = tmp_path / arch_res["spill_path"]
    assert spilled_arch.is_file()
    raw_arch = spilled_arch.read_bytes()
    assert hashlib.sha256(raw_arch).hexdigest() == arch_res["spill_sha256"]
    assert len(json.loads(raw_arch)["violations"]) == 40

    # Verify praxis_harness.spill.read_slice reads the spilled artifact cleanly.
    sliced = read_slice(tmp_path, f"{arch_res['artifact_uri']}#lines=1..20")
    assert payload_size(sliced) <= SPILL_BYTES
    assert sliced["total_lines"] > 20

    # 2. Large logos.witness-v1 (many conflicting hard tasks in Clingo UNSAT core > 2,048 bytes).
    many_tasks = [{"id": f"hard_commitment_item_{i:03d}", "hours": 1.0, "hard": True} for i in range(90)]
    witness_res = adapter.plan_clingo("huge_overcommit", many_tasks, capacity_hours=85.0)
    assert payload_size(witness_res) < SPILL_BYTES
    assert witness_res["schema"] == LOGOS_WITNESS_SCHEMA
    assert witness_res["spilled"] is True
    assert witness_res["spill_bytes"] > SPILL_BYTES
    assert (tmp_path / witness_res["spill_path"]).is_file()
    SPILL_DIGEST_SCHEMA.validate(witness_res["spill_digest"])

    # 3. Large logos.receipt-v1 (large HiGHS solution vector > 2,048 bytes).
    many_vars = [{"name": f"var_alloc_{i:04d}", "cost": 1.5, "lb": 0.0, "ub": 10.0} for i in range(180)]
    highs_res = adapter.optimize_highs("wide_lp", variables=many_vars)
    assert payload_size(highs_res) < SPILL_BYTES
    assert highs_res["schema"] == LOGOS_RECEIPT_SCHEMA
    assert highs_res["spilled"] is True
    assert highs_res["spill_bytes"] > SPILL_BYTES
    assert (tmp_path / highs_res["spill_path"]).is_file()

    # 4. Large logos.envelope-v1 (large polytope clamp table > 2,048 bytes) with custom spill dir.
    large_envelope: dict[str, Any] = {
        "schema": LOGOS_ENVELOPE_SCHEMA,
        "source_receipt_id": "rcpt_logos_01JG9",
        "solver": "bitwuzla-0.11.1+sby",
        "proof_status": "PROVEN_UNBOUNDED",
        "non_vacuous_covers_hit": 14,
        "operating_bounds": {
            "parameter_clamps": [
                {"expr": f"clamp_{i:03d} <= {i * 3 + 17}", "proven": True} for i in range(90)
            ]
        },
    }
    env_res, env_meta = contain_logos_output(
        tmp_path,
        large_envelope,
        fence=Fence(1),
        spill_dir=".techne/capture/logos_spills",
    )
    assert env_meta is not None
    assert payload_size(env_res) < SPILL_BYTES
    assert env_res["schema"] == LOGOS_ENVELOPE_SCHEMA
    assert env_res["spilled"] is True
    assert env_res["spill_path"].startswith(".techne/capture/logos_spills/")
    assert (tmp_path / env_res["spill_path"]).is_file()


# ---------------------------------------------------------------------------
# 3. Zero-Content ADR-0014 Trace Propagation & Live HTTP :8300 (_NoSignalServer)
# ---------------------------------------------------------------------------


def test_zero_content_telemetry_and_w3c_traceparent_over_http(tmp_path: Path) -> None:
    allowed_keys = {
        "aristoteles.logos.lane",
        "aristoteles.logos.verdict",
        "aristoteles.logos.plane",
        "aristoteles.oikos.heavy_solver_flock_wait_ms",
    }
    assert allowed_keys <= CANONICAL_ATTRIBUTE_KEYS

    forbidden_keys = {
        "aristoteles.logos.raw_spec",
        "aristoteles.logos.raw_proof",
        "aristoteles.logos.raw_source",
        "aristoteles.logos.raw_facts",
        "aristoteles.logos.raw_witness",
    }
    assert forbidden_keys <= FORBIDDEN_CONTENT_KEYS
    for key in sorted(forbidden_keys):
        with pytest.raises(TelemetryInvariantError) as exc:
            validate_attribute(key, "RAW_SECRET_SPEC")
        assert exc.value.code == "obs_inv_01_forbidden_content_attribute"

    cleaned, dropped = scrub_span_attributes({
        "aristoteles.logos.lane": "heavy",
        "aristoteles.logos.plane": "temporal_itp",
        "aristoteles.logos.verdict": "PROVEN_UNBOUNDED",
        "aristoteles.oikos.heavy_solver_flock_wait_ms": 22,
        "aristoteles.logos.raw_spec": "SECRET_TLA_SOURCE",
        "aristoteles.logos.raw_proof": "SECRET_LEAN_PROOF",
    })
    assert dropped == 2
    assert cleaned["aristoteles.logos.lane"] == "heavy"
    assert cleaned["aristoteles.oikos.heavy_solver_flock_wait_ms"] == 22
    assert cleaned["aristoteles.oikos.otlp_schema_violation_count"] == 2

    # Start live in-process HTTP MCP server using _NoSignalServer.
    captured_rpc: list[dict[str, Any]] = []
    captured_headers: list[dict[str, str]] = []
    server_adapter = LogosMcpAdapter(workspace=tmp_path / "server_ws", mode="local")
    mcp_app = build_logos_mcp_server(server_adapter, stateless_http=True).streamable_http_app()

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

    secret_sentinels = (
        "SECRET_SPEC_SENTINEL_TLA_8300",
        "SECRET_PROOF_SENTINEL_LEAN_8300",
        "SECRET_SOURCE_SENTINEL_GLOSSA_8300",
        "SECRET_FACTS_SENTINEL_ARCH_8300",
    )
    forwarded_otlp: list[dict[str, Any]] = []
    traces_path = tmp_path / "logos_traces.parquet"
    root_ctx = W3CTraceContext.new_root(tracestate="aristoteles=logos")
    recorder = TelemetryRecorder(
        process_id="proc_adr0021_http",
        node_id="logos_node",
        attempt_id=1,
        profile="formal-verifier",
        phase="check",
        custody_class="public_reference",
        traces_path=traces_path,
        otlp_endpoint="http://127.0.0.1:4318",
        otlp_sender=lambda url, payload: forwarded_otlp.append({"url": url, "payload": payload}),
        root_context=root_ctx,
    )

    async def run_client_over_http() -> list[dict[str, Any]]:
        uv = _NoSignalServer(uvicorn.Config(capturing_asgi, host="127.0.0.1", port=0, log_level="error"))
        task = asyncio.create_task(uv.serve())
        while not uv.started:
            await asyncio.sleep(0.01)
        port = uv.servers[0].sockets[0].getsockname()[1]
        try:
            client = LogosMcpAdapter(
                workspace=tmp_path / "client_ws",
                endpoint=f"http://127.0.0.1:{port}",
                mode="http",
                fallback_local=False,
                telemetry=recorder,
            )

            def _invoke_all() -> list[dict[str, Any]]:
                with trace_context_scope(root_ctx):
                    r1 = client.check_arch(
                        "pack-modulo-custody-v1",
                        {"plugin_import": [{"id": secret_sentinels[3], "imported_module": "@modulo/core", "line": 1}]},
                    )
                    r2 = client.check_lean(
                        "Logos.Kernel.Safe",
                        source=f"-- {secret_sentinels[1]}\ntheorem ok : True := trivial",
                        axioms_used=["propext"],
                    )
                    r3 = client.verify_spec(
                        "PraxisFence",
                        spec_kind="tla",
                        source=f"\\* {secret_sentinels[0]}\nInit == x = 0 /\\ Next == x' = x + 1",
                        cover_obligations=[{"id": "cov_step", "reachable": True, "hits": 4}],
                    )
                    r4 = client.optimize_highs(
                        "lp_heavy",
                        num_vars=5001,
                        variables=[{"name": "x0", "cost": 1.0, "lb": 0.0, "ub": 10.0}],
                    )
                    r5 = client.plan_clingo(
                        "cycle_unsat",
                        capacity_hours=10.0,
                        tasks=[{"id": "a", "hours": 8, "hard": True}, {"id": "b", "hours": 8, "hard": True}],
                    )
                    r6 = client.emit_glossa(
                        "PraxisFence",
                        "rust",
                        proof_receipt=r3,
                        source=secret_sentinels[2],
                    )
                    return [r1, r2, r3, r4, r5, r6]

            return await asyncio.to_thread(_invoke_all)
        finally:
            uv.should_exit = True
            await task

    results = asyncio.run(run_client_over_http())
    assert [r["verdict"] for r in results] == [
        "PASS",
        "PROVEN_UNBOUNDED",
        "PROVEN_UNBOUNDED",
        "OPTIMAL_SAT",
        "UNSAT",
        "PROVEN_UNBOUNDED",
    ]
    assert all(payload_size(r) < SPILL_BYTES for r in results)

    # W3C _meta.traceparent & tracestate + HTTP traceparent header propagated to all 6 outbound calls.
    assert len(captured_rpc) == 6
    sent_tps = {rpc["params"]["_meta"]["traceparent"] for rpc in captured_rpc}
    assert all(rpc["params"]["_meta"]["tracestate"] == "aristoteles=logos" for rpc in captured_rpc)
    assert all(W3CTraceContext.parse_traceparent(tp) is not None for tp in sent_tps)
    assert all(W3CTraceContext.parse_traceparent(tp).trace_id == root_ctx.trace_id for tp in sent_tps)  # type: ignore[union-attr]
    assert sent_tps <= {h.get("traceparent", "") for h in captured_headers}

    # Flush 0600 traces.parquet and assert ZERO raw spec/proof/source/facts sentinel strings!
    recorder.flush()
    raw_pq = _assert_parquet_0600(traces_path)
    otlp_dump = json.dumps(forwarded_otlp)
    for sentinel in secret_sentinels:
        assert sentinel.encode("utf-8") not in raw_pq
        assert sentinel not in otlp_dump

    rows = read_traces_parquet(traces_path)
    assert len(rows) == 6
    by_name = {r["name"]: json.loads(r["attributes_json"]) for r in rows}
    assert by_name["tools/call logos/check_arch"]["aristoteles.logos.lane"] == "fast"
    assert by_name["tools/call logos/check_arch"]["aristoteles.logos.plane"] == "datalog"
    assert by_name["tools/call logos/check_arch"]["aristoteles.logos.verdict"] == "PASS"
    assert by_name["tools/call logos/check_arch"]["aristoteles.oikos.heavy_solver_flock_wait_ms"] == 0

    assert by_name["tools/call logos/check_lean"]["aristoteles.logos.lane"] == "heavy"
    assert by_name["tools/call logos/check_lean"]["aristoteles.oikos.heavy_solver_flock_wait_ms"] > 0

    assert by_name["tools/call logos/verify_spec"]["aristoteles.logos.lane"] == "heavy"
    assert by_name["tools/call logos/verify_spec"]["aristoteles.oikos.heavy_solver_flock_wait_ms"] > 0

    assert by_name["tools/call logos/optimize_highs"]["aristoteles.logos.lane"] == "heavy"
    assert by_name["tools/call logos/plan_clingo"]["aristoteles.logos.lane"] == "fast"
    assert by_name["tools/call logos/plan_clingo"]["aristoteles.logos.verdict"] == "UNSAT"
    assert by_name["tools/call logos/emit_glossa"]["aristoteles.logos.plane"] == "glossa"


# ---------------------------------------------------------------------------
# 4. End-to-End AgentExecutor + PrefixGuard (>= 0.85) + Fixture & Profile Wiring
# ---------------------------------------------------------------------------


def test_prefix_guard_preservation_and_fixture_profile_wiring_e2e(tmp_path: Path) -> None:
    # 1. Verify tests/fixtures/suite_mcp.py registers all 6 Logos tools.
    suite_src = (ROOT / "tests" / "fixtures" / "suite_mcp.py").read_text()
    for tool_short in ("check_arch", "check_lean", "verify_spec", "optimize_highs", "plan_clingo", "emit_glossa"):
        assert tool_short in suite_src

    # 2. Verify profiles/formal-verifier.toml validates against schema, lints cleanly, and declares all 6 scopes.
    fv_path = PROFILES_DIR / "formal-verifier.toml"
    PLAYBOOK_SCHEMA.validate(tomllib.loads(fv_path.read_text()))
    assert lint([fv_path])[0]["ok"]
    fv_prof = load_profile(fv_path)
    assert set(LOGOS_TOOL_REGISTRY) <= set(fv_prof.scopes)

    # 3. End-to-end AgentExecutor run with formal-verifier over live HTTP MCP (_NoSignalServer).
    ws_root = tmp_path / "ws"
    workspaces = LocalWorkspaces(ws_root)
    handle = workspaces.create("proc_adr0021_e2e")
    ws_path = workspaces.path_for(handle, "proc_adr0021_e2e")

    logos_adapter = LogosMcpAdapter(workspace=ws_path, mode="local")
    mcp_app = build_logos_mcp_server(logos_adapter, stateless_http=True).streamable_http_app()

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

    secret_e2e_spec = "SECRET_E2E_RAW_TLA_SPEC_DO_NOT_LOG"
    many_imports = [
        {"id": f"plugin_{i:03d}", "imported_module": "pg", "file": f"plugins/p{i:03d}/repo.ts", "line": i + 1}
        for i in range(36)
    ]
    final_result = {
        "spec": "PraxisFence.tla",
        "verdict": "proved",
        "vacuous": False,
        "counterexample": "",
        "assumptions": ["standard Lean axioms only", "cover obligations satisfied"],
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

    verified_receipt = logos_adapter.verify_spec(
        "PraxisFence",
        spec_kind="tla",
        cover_obligations=[{"id": "cov_step", "reachable": True, "hits": 5}],
    )

    scripted = PrefixCheckedModel([
        ModelTurn(
            tool_calls=(
                ToolCall("t1", "invoke_capability", {
                    "server": "logos",
                    "tool": "check_arch",
                    "arguments": {"pack_id": "pack-modulo-custody-v1", "facts": {"plugin_import": many_imports}},
                }),
            ),
            usage={"input_tokens": 180, "output_tokens": 30, "cache_read_input_tokens": 2000},
        ),
        ModelTurn(
            tool_calls=(
                ToolCall("t2", "invoke_capability", {
                    "server": "logos",
                    "tool": "verify_spec",
                    "arguments": {
                        "spec_id": "PraxisFence",
                        "spec_kind": "tla",
                        "source": f"\\* {secret_e2e_spec}\nInit == x = 0",
                        "cover_obligations": [{"id": "cov_step", "reachable": True, "hits": 5}],
                    },
                }),
            ),
            usage={"input_tokens": 120, "output_tokens": 30, "cache_read_input_tokens": 2500},
        ),
        ModelTurn(
            tool_calls=(
                ToolCall("t3", "invoke_capability", {
                    "server": "logos",
                    "tool": "check_lean",
                    "arguments": {
                        "module_name": "Logos.Kernel.Safe",
                        "source": "theorem ok : True := trivial",
                        "axioms_used": ["propext"],
                    },
                }),
            ),
            usage={"input_tokens": 120, "output_tokens": 30, "cache_read_input_tokens": 2800},
        ),
        ModelTurn(
            tool_calls=(
                ToolCall("t4", "invoke_capability", {
                    "server": "logos",
                    "tool": "plan_clingo",
                    "arguments": {
                        "plan_id": "sprint_overcommit",
                        "capacity_hours": 40.0,
                        "tasks": [
                            {"id": "t_a", "hours": 25, "hard": True},
                            {"id": "t_b", "hours": 20, "hard": True},
                        ],
                    },
                }),
            ),
            usage={"input_tokens": 110, "output_tokens": 30, "cache_read_input_tokens": 3000},
        ),
        ModelTurn(
            tool_calls=(
                ToolCall("t5", "invoke_capability", {
                    "server": "logos",
                    "tool": "emit_glossa",
                    "arguments": {
                        "model_id": "PraxisFence",
                        "target": "rust",
                        "proof_receipt": verified_receipt,
                    },
                }),
            ),
            usage={"input_tokens": 110, "output_tokens": 30, "cache_read_input_tokens": 3200},
        ),
        ModelTurn(
            text=json.dumps(final_result),
            usage={"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 3400},
        ),
    ])

    async def run_e2e() -> Any:
        uv = _NoSignalServer(uvicorn.Config(capturing_asgi, host="127.0.0.1", port=0, log_level="error"))
        task = asyncio.create_task(uv.serve())
        while not uv.started:
            await asyncio.sleep(0.01)
        port = uv.servers[0].sockets[0].getsockname()[1]

        profile = PROFILES.profiles["formal-verifier"]
        executor = AgentExecutor(
            workspaces,
            Fence(1),
            lambda _req: scripted,
            max_turns=12,
            sandbox_for=lambda _req, _p: _NoopSandbox(),  # type: ignore[arg-type,return-value]
            connectors={"logos": Connector("logos", "http", url=f"http://127.0.0.1:{port}/mcp")},
            profiles=PROFILES,
            unreviewed=True,
            prices={"PrefixCheckedModel": Price(input=1.0, output=1.0)},
            custody_class="public_reference",
        )
        spec = ProcessSpec(
            "ADR-0021 logos-mcp E2E",
            "harness",
            inputs={"spec": "PraxisFence.tla"},
            metadata={"harness": {"profile": "formal-verifier", "depth": "recon"}},
        )
        req = ExecutionRequest(
            "proc_adr0021_e2e",
            "att_adr0021",
            spec,
            handle.workspace_id,
            ws_path,
            authority_json=json.dumps(profile.capabilities()),
        )
        try:
            ctrl = await executor.start(req)
            assert ctrl.applied, ctrl.reason
            return await executor.collect_result("att_adr0021")
        finally:
            uv.should_exit = True
            await task

    outcome = asyncio.run(run_e2e())
    assert outcome.status == OutcomeStatus.COMPLETED
    assert json.loads(outcome.stdout) == final_result

    # 1. PrefixGuard froze 1 byte-identical head across all turns.
    assert len(seen_heads) == 1
    assert guard.prefix_sha256 is not None

    # 2. All 5 tool replies stayed strictly < 2,048 bytes; large check_arch spilled to .praxis/artifacts/.
    tool_replies = [
        json.loads(m["content"])
        for m in scripted.calls[-1]
        if m["role"] == "tool" and m["name"] == "invoke_capability"
    ]
    assert len(tool_replies) == 5
    for reply in tool_replies:
        assert payload_size(reply) < SPILL_BYTES
    assert tool_replies[0]["spilled"] is True
    assert tool_replies[0]["spill_bytes"] > SPILL_BYTES
    assert (ws_path / tool_replies[0]["spill_path"]).is_file()
    assert tool_replies[1]["verdict"] == "PROVEN_UNBOUNDED"
    assert tool_replies[2]["verdict"] == "PROVEN_UNBOUNDED"
    assert tool_replies[3]["verdict"] == "UNSAT"
    assert tool_replies[4]["emitted"] is True

    # 3. W3C _meta.traceparent propagated to all 5 outbound MCP tools/call frames.
    assert len(captured_rpc) == 5
    assert all(W3CTraceContext.parse_traceparent(rpc["params"]["_meta"]["traceparent"]) is not None for rpc in captured_rpc)

    # 4. Zero-content traces.parquet (0600), scorecard PASS, prefix_cache_hit_ratio >= 0.85, Logos tags present.
    traces_path = ws_path / TELEMETRY_DIR / "traces.parquet"
    raw_pq = _assert_parquet_0600(traces_path)
    assert secret_e2e_spec.encode("utf-8") not in raw_pq

    rows = read_traces_parquet(traces_path)
    scorecard = evaluate_trajectory(rows)
    assert scorecard.verdict == "PASS", scorecard.to_dict()
    assert scorecard.prefix_cache_hit_ratio >= 0.85
    assert scorecard.total_spill_bytes > SPILL_BYTES
    assert scorecard.heavy_flock_wait_seconds > 0.0
    assert scorecard.verification_present is True
    assert scorecard.scrubber_redactions == 0
    assert scorecard.otlp_schema_violation_count == 0

    mcp_by_name = {r["name"]: json.loads(r["attributes_json"]) for r in rows if r["mcp_tool_outcome"] is not None}
    assert mcp_by_name["tools/call logos/check_arch"]["aristoteles.logos.lane"] == "fast"
    assert mcp_by_name["tools/call logos/verify_spec"]["aristoteles.logos.lane"] == "heavy"
    assert mcp_by_name["tools/call logos/verify_spec"]["aristoteles.oikos.heavy_solver_flock_wait_ms"] > 0
    assert mcp_by_name["tools/call logos/check_lean"]["aristoteles.logos.lane"] == "heavy"
    assert mcp_by_name["tools/call logos/plan_clingo"]["aristoteles.logos.verdict"] == "UNSAT"
    assert mcp_by_name["tools/call logos/emit_glossa"]["aristoteles.logos.plane"] == "glossa"
    assert "aristoteles.chora.lane" not in mcp_by_name["tools/call logos/check_arch"]
