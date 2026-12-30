"""Workflow Suite v2.1 tests: depth-tier ceilings, < 2s human-gate pause/checkpoint, and lossless resume."""

import asyncio
import json
import time
from pathlib import Path

import pytest
from praxis.executors.outcomes import OutcomeStatus
from praxis.executors.protocol import ExecutionRequest
from praxis.executors.remote import RemoteExecutor
from praxis.kernel.spec import ProcessSpec
from praxis.remote.asgi import WorkerApplication
from praxis.remote.heartbeat import Heartbeats, RegistryRPC
from praxis.remote.workers import WorkerRegistry
from praxis.storage.sqlite import SQLiteStore
from praxis.transport.http import TransportError
from praxis.workspaces.local import LocalWorkspaces
from praxis.workspaces.protocol import WorkspaceHandle

from praxis_harness.checkpoint import CheckpointStore
from praxis_harness.executor import AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.ledger import TurnLedger
from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall
from praxis_harness.profiles import ProfileLibrary
from praxis_harness.routing import Price
from praxis_harness.worker import HarnessWorker

from conftest import ASGITransport, requires_bwrap

ROOT = Path(__file__).parents[1]
PROFILES = ProfileLibrary.load(ROOT / "profiles")
USAGE = {"input_tokens": 500, "output_tokens": 20}

CANONICAL_COMMANDS = frozenset({
    "/audit", "/bounty-scout", "/autopsy", "/patch-verify", "/hunt",
    "/implement", "/verify-spec", "/sim-system", "/stress-test", "/doc-repo",
    "/research", "/onboard-pack", "/backfill", "/sentinel",
    "/co-design", "/bom-source",
    "/capacity-tune",
    "/triage-capture", "/ledger-reconcile", "/review-week",
})
CANONICAL_PROFILES = frozenset({
    "formal-verifier", "systems-modeler", "data-engineer", "software-builder",
})


def _registry(tmp_path: Path):
    store = SQLiteStore(tmp_path / "kernel.db")
    workers = WorkerRegistry(store, lambda credential, worker_id: "operator" if credential == "Bearer reg" else None)
    heartbeats = Heartbeats(workers)
    return workers, heartbeats, ASGITransport(WorkerApplication(RegistryRPC(heartbeats)), "reg")


def _worker(tmp_path: Path, transport, model_for) -> HarnessWorker:
    return HarnessWorker(
        "harness-1", tmp_path / "worker", transport, "kernel", model_for,
        heartbeat_seconds=0.05, lease_seconds=5, profiles=PROFILES,
        prices={"ScriptedModel": Price(input=1.0, output=1.0)},
    )


def _dispatch(tmp_path: Path, registered, app, *, attempt: str = "a1", resume: bool = False,
              handle: WorkspaceHandle | None = None, harness: dict | None = None, inputs: dict | None = None):
    controller = LocalWorkspaces(tmp_path / "controller")
    handle = handle or controller.create("p-suite")
    path = controller.path_for(handle, "p-suite")
    adapter = RemoteExecutor(registered, "harness", controller, ASGITransport(app, "kernel"),
                             features=frozenset({"cancel"}))
    meta = {**(harness or {}), **({"resume": True} if resume else {})}
    spec = ProcessSpec("workflow suite mission", "remote", inputs=inputs or {}, metadata={"harness": meta})
    req = ExecutionRequest("p-suite", attempt, spec, handle.workspace_id, path)
    return adapter, req, handle, path


def test_canonical_20_commands_and_4_profiles_expose_all_three_depth_tiers():
    catalogue = PROFILES.catalogue()
    by_name = {entry["name"]: entry for entry in catalogue["playbooks"]}
    commands = {entry["command"] for entry in catalogue["playbooks"] if entry["command"]}
    assert CANONICAL_COMMANDS <= commands
    assert CANONICAL_PROFILES <= set(by_name)
    for name in CANONICAL_PROFILES:
        assert set(by_name[name]["depths"]) == {"recon", "deep", "campaign"}
    for entry in catalogue["playbooks"]:
        if entry["command"]:
            depths = entry["depths"]
            assert set(depths) == {"recon", "deep", "campaign"}
            assert depths["recon"]["subagents"] == 0
            assert depths["recon"]["wall_seconds"] <= depths["deep"]["wall_seconds"] <= depths["campaign"]["wall_seconds"]
            assert depths["recon"]["output_tokens"] <= depths["deep"]["output_tokens"] <= depths["campaign"]["output_tokens"]


@requires_bwrap
def test_depth_tier_ceilings_enforce_wall_cost_tokens_and_subagents_strictly(tmp_path):
    workspaces = LocalWorkspaces(tmp_path / "ws")

    # 1. recon removes delegate_subprocess (subagents == 0) and refuses attempts to widen above depth limits.
    handle = workspaces.create("p-recon")
    path = workspaces.path_for(handle, "p-recon")
    seen_tools: list[list[str]] = []

    class InspectModel(ScriptedModel):
        async def complete(self, system, tools, messages):
            seen_tools.append([t["name"] for t in tools])
            return await super().complete(system, tools, messages)

    model = InspectModel([
        ModelTurn(usage=USAGE, tool_calls=(ToolCall("1", "delegate_subprocess", {"objective": "child"}),)),
        ModelTurn(usage=USAGE, text=json.dumps({
            "spec": "spec.tla", "verdict": "proved", "vacuous": False, "counterexample": "", "assumptions": [],
        })),
    ])
    executor = AgentExecutor(workspaces, Fence(1), lambda r: model, profiles=PROFILES, unreviewed=True,
                             prices={"InspectModel": Price(input=1.0, output=1.0)})
    # Try to widen recon limits via metadata.harness.limits; depth ceiling must win (strictest).
    spec = ProcessSpec("work", "harness", inputs={"spec": "spec.tla"}, metadata={"harness": {
        "profile": "formal-verifier", "depth": "recon",
        "limits": {"wall_seconds": 99999, "input_tokens": 99999999, "output_tokens": 99999999},
    }})
    req = ExecutionRequest("p-recon", "a1", spec, handle.workspace_id, path)

    async def run_recon():
        ctrl = await executor.start(req)
        assert ctrl.applied
        return await executor.collect_result("a1")

    outcome = asyncio.run(run_recon())
    assert outcome.status == OutcomeStatus.COMPLETED
    assert "delegate_subprocess" not in seen_tools[0]
    first_payload = json.loads(model.calls[0][0]["content"])
    recon_depth = PROFILES.profiles["formal-verifier"].depths["recon"]
    assert first_payload["limits"]["wall_seconds"] == recon_depth.limits.wall_seconds
    assert first_payload["limits"]["input_tokens"] == recon_depth.limits.input_tokens
    assert first_payload["limits"]["output_tokens"] == recon_depth.limits.output_tokens
    assert first_payload["limits"]["subagents"] == 0
    tool_reply = json.loads(model.calls[1][-1]["content"])
    assert tool_reply == {"error": "tool_not_in_playbook"}

    # 2. wall_seconds ceiling interrupts a slow turn promptly with harness_budget_exhausted(wall_seconds).
    handle2 = workspaces.create("p-wall")
    path2 = workspaces.path_for(handle2, "p-wall")

    class HangingModel:
        async def complete(self, system, tools, messages):
            await asyncio.sleep(10)
            return ModelTurn(text="late", usage=USAGE)

    executor2 = AgentExecutor(workspaces, Fence(1), lambda r: HangingModel(), profiles=PROFILES, unreviewed=True,
                              prices={"HangingModel": Price(input=1.0, output=1.0)})
    spec2 = ProcessSpec("work", "harness", inputs={"spec": "spec.tla"}, metadata={"harness": {
        "profile": "formal-verifier", "depth": "deep", "limits": {"wall_seconds": 0.15},
    }})
    req2 = ExecutionRequest("p-wall", "a2", spec2, handle2.workspace_id, path2)

    async def run_wall():
        start = time.monotonic()
        assert (await executor2.start(req2)).applied
        out = await executor2.collect_result("a2")
        return out, time.monotonic() - start

    out2, elapsed = asyncio.run(run_wall())
    assert (out2.status, out2.reason, out2.stderr) == (OutcomeStatus.PARTIAL, "harness_budget_exhausted", "wall_seconds")
    assert elapsed < 1.5

    # 3. cost_usd and input_tokens ceilings stop runs cleanly at the turn boundary.
    for limit_key, limit_val in (("cost_usd", 0.0004), ("input_tokens", 800)):
        h = workspaces.create(f"p-{limit_key}")
        p = workspaces.path_for(h, f"p-{limit_key}")
        loop_model = ScriptedModel([
            ModelTurn(usage=USAGE, tool_calls=(ToolCall(str(i), "workspace_fs", {"op": "list", "path": "."}),))
            for i in range(6)
        ])
        ex = AgentExecutor(workspaces, Fence(1), lambda r, m=loop_model: m, profiles=PROFILES, unreviewed=True,
                           prices={"ScriptedModel": Price(input=1.0, output=1.0)})
        sp = ProcessSpec("work", "harness", inputs={"spec": "spec.tla"}, metadata={"harness": {
            "profile": "formal-verifier", "depth": "campaign", "limits": {limit_key: limit_val},
        }})
        rq = ExecutionRequest(f"p-{limit_key}", f"a-{limit_key}", sp, h.workspace_id, p)

        async def run_limit(executor_inst=ex, req_inst=rq):
            assert (await executor_inst.start(req_inst)).applied
            return await executor_inst.collect_result(req_inst.attempt_id)

        res = asyncio.run(run_limit())
        assert (res.status, res.reason, res.stderr) == (OutcomeStatus.PARTIAL, "harness_budget_exhausted", limit_key)


@requires_bwrap
def test_effect_release_gate_checkpoints_and_exits_under_2s_then_resumes_losslessly(tmp_path):
    workspaces = LocalWorkspaces(tmp_path / "ws")
    handle = workspaces.create("p-gate")
    path = workspaces.path_for(handle, "p-gate")
    store = SQLiteStore(tmp_path / "worker.db")
    checkpoints = CheckpointStore(store)

    stage_call = ToolCall("c1", "stage_effect", {
        "key": "release-card", "kind": "message_send", "target": "modulo-inbox",
        "payload": {"text": "approve release", "metadata": {"gate": "effect_release"}},
    })
    first_model = ScriptedModel([
        ModelTurn(usage=USAGE, tool_calls=(stage_call,)),
        ModelTurn(usage=USAGE, text="should not run before human approval"),
    ])
    executor = AgentExecutor(workspaces, Fence(1), lambda r: first_model, checkpoints=checkpoints)
    req1 = ExecutionRequest("p-gate", "a1", ProcessSpec("stage release", "harness"), handle.workspace_id, path)

    async def run_first():
        t0 = time.monotonic()
        assert (await executor.start(req1)).applied
        outcome = await executor.collect_result("a1")
        return outcome, time.monotonic() - t0

    outcome1, elapsed = asyncio.run(run_first())
    assert elapsed < 2.0, f"effect_release pause took {elapsed:.3f}s"
    assert (outcome1.status, outcome1.reason) == (OutcomeStatus.PARTIAL, "harness_paused")
    body = json.loads(outcome1.stdout)
    assert body["turn"] == 1 and body["pause_reason"] == "effect_release"
    assert len(first_model.calls) == 1  # exited right after turn 1, did not run turn 2

    # Verify worker.db has both the TurnLedger outcome and CheckpointStore snapshot for turn 1.
    ledger = TurnLedger(store)
    assert ledger.session("p-gate")["status"] == "harness_paused"
    assert checkpoints.load("p-gate").turn == 1

    # Resume after human approval from worker.db: continues at turn 2 without repeating stage_effect.
    second_model = ScriptedModel([ModelTurn(usage=USAGE, text="released cleanly")])
    resumed = AgentExecutor(workspaces, Fence(2), lambda r: second_model, checkpoints=checkpoints)
    req2 = ExecutionRequest("p-gate", "a2", ProcessSpec("stage release", "harness", metadata={"harness": {"resume": True}}),
                            handle.workspace_id, path)

    async def run_resume():
        ctrl = await resumed.start(req2)
        assert ctrl.applied and ctrl.reason == "restored"
        return await resumed.collect_result("a2")

    outcome2 = asyncio.run(run_resume())
    assert (outcome2.status, outcome2.reason, outcome2.stdout) == (OutcomeStatus.COMPLETED, "harness_completed", "released cleanly")
    assert second_model.calls[0][:len(first_model.calls[0])] == first_model.calls[0]
    assert [m["role"] for m in second_model.calls[0][len(first_model.calls[0]):]] == ["assistant", "tool"]
    assert ledger.session("p-gate")["status"] == "harness_completed"


@requires_bwrap
@pytest.mark.parametrize("trigger", ["http_pause_modulo_gate", "http_steer_effect_release", "executor_signal_modulo_gate"])
def test_human_gate_pause_interrupts_slow_model_under_2s_and_resumes_from_worker_db(tmp_path, trigger):
    entered_turn2 = asyncio.Event()

    class SlowSecondTurn(ScriptedModel):
        async def complete(self, system, tools, messages):
            if len(self.calls) == 1:
                self.calls.append(list(messages))
                entered_turn2.set()
                await asyncio.sleep(30)
                return ModelTurn(text="never reached", usage=USAGE)
            return await super().complete(system, tools, messages)

    first_model = SlowSecondTurn([
        ModelTurn(usage=USAGE, tool_calls=(ToolCall("w1", "workspace_fs", {
            "op": "write", "path": "step1.txt", "content": "done",
        }),)),
    ])
    _, _, transport = _registry(tmp_path)
    worker = _worker(tmp_path, transport, lambda r: first_model)

    async def pause_and_resume():
        registered = await worker.register()
        assert await worker.heartbeat()
        adapter, req1, handle, path = _dispatch(tmp_path, registered, worker.app(), attempt="a1")
        assert (await adapter.start(req1)).applied
        await asyncio.wait_for(entered_turn2.wait(), 5)

        t0 = time.monotonic()
        if trigger == "http_pause_modulo_gate":
            reply = await ASGITransport(worker.app(), "kernel").request("POST", "/v1/worker/pause", {
                "process_id": "p-suite", "generation": registered.generation, "reason": "modulo_gate",
            })
            assert reply["accepted"] and reply["reason"] == "modulo_gate" and reply["lands"] == "immediate"
            expected_reason = "modulo_gate"
        elif trigger == "http_steer_effect_release":
            reply = await ASGITransport(worker.app(), "kernel").request("POST", "/v1/worker/steer", {
                "process_id": "p-suite", "generation": registered.generation, "action": "effect_release",
            })
            assert reply["accepted"] and reply["reason"] == "effect_release" and reply["lands"] == "immediate"
            expected_reason = "effect_release"
        else:
            ctrl = await worker.executor.signal("a1", "modulo_gate")
            assert ctrl.applied and ctrl.reason == "pausing"
            expected_reason = "modulo_gate"

        outcome1 = await adapter.collect_result("a1")
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"{trigger} took {elapsed:.3f}s (must be < 2s)"
        assert (outcome1.status, outcome1.reason) == (OutcomeStatus.PARTIAL, "harness_paused")
        payload = json.loads(outcome1.stdout)
        assert payload["turn"] == 1 and payload["pause_reason"] == expected_reason
        assert (path / "step1.txt").read_text() == "done"

        # New worker incarnation opens the exact same worker.db and resumes losslessly from turn 1.
        second_model = ScriptedModel([ModelTurn(usage=USAGE, text="resumed after gate")])
        worker2 = _worker(tmp_path, transport, lambda r: second_model)
        registered2 = await worker2.register()
        assert registered2.generation == registered.generation + 1
        assert worker2.executor.checkpoints.load("p-suite").turn == 1
        assert worker2.executor.ledger.session("p-suite")["status"] == "harness_paused"

        adapter2, req2, _, path2 = _dispatch(tmp_path, registered2, worker2.app(), attempt="a2", resume=True, handle=handle)
        assert (await adapter2.start(req2)).applied
        outcome2 = await adapter2.collect_result("a2")
        return outcome2, second_model, path2

    outcome2, second_model, path2 = asyncio.run(pause_and_resume())
    assert (outcome2.status, outcome2.reason, outcome2.stdout) == (
        OutcomeStatus.COMPLETED, "harness_completed", "resumed after gate"
    )
    assert (path2 / "step1.txt").read_text() == "done"
    assert len(second_model.calls) == 1
    assert [m["role"] for m in second_model.calls[0]] == ["user", "assistant", "tool"]


@requires_bwrap
def test_pause_endpoint_enforces_auth_and_generation_fence(tmp_path):
    _, _, transport = _registry(tmp_path)
    worker = _worker(tmp_path, transport, lambda r: ScriptedModel([ModelTurn(text="ok", usage=USAGE)]))

    async def go():
        registered = await worker.register()
        codes = []
        for token, payload in (
            ("wrong", {"process_id": "p", "generation": registered.generation}),
            ("kernel", {"process_id": "p", "generation": registered.generation + 1}),
            ("kernel", {"process_id": "p", "generation": registered.generation}),
            ("kernel", {"process_id": "", "generation": registered.generation}),
        ):
            try:
                await ASGITransport(worker.app(), token).request("POST", "/v1/worker/pause", payload)
            except TransportError as exc:
                codes.append(exc.status)
        return codes

    assert asyncio.run(go()) == [403, 409, 409, 422]


@requires_bwrap
def test_security_auditor_substrate_neutral_scopes_and_prefix_invariance(tmp_path):
    from praxis_harness.prefix import PrefixGuard
    from test_router import execute

    profile = ProfileLibrary.load(ROOT / "profiles").profiles["security-auditor"]
    assert list(profile.phases) == [f"p{n}" for n in range(11)]
    assert profile.first_phase == "p0"
    assert {
        "audit-core", "basanos-mcp", "slither", "joern", "ghidra", "chora", "laplace", "logos", "modulo"
    } == set(profile.servers)
    assert "audit-core/fork_test" not in profile.scopes
    assert "audit-core/disclosure" not in profile.scopes

    # Phase-scoped GrantView gating across basanos-mcp, EVM, native, economic, formal, and Modulo scopes + PrefixGuard.
    steps = [
        ("audit-core", "scope_recon"),
        ("slither", "list_functions"),  # refused in p0 (not in phase)
        "p1",
        ("basanos-mcp", "cpg_slice"),
        ("slither", "list_functions"),
        ("joern", "backward_slice"),
        ("ghidra", "decompile_function"),
        "p2",
        ("basanos-mcp", "spec_claim_crosswalk"),
        ("chora", "hunt_econ"),
        ("logos", "verify_datalog_equivalence"),
        "p6",
        ("basanos-mcp", "run_exploit_and_replay"),
        ("laplace", "load_bundle"),
        ("laplace", "export_replay_receipt"),
        "p8",
        ("basanos-mcp", "triage_severity_and_report"),
        ("logos", "solve_cutset_or_frontier"),
        ("modulo", "post_inbox_card"),
    ]
    control, results, calls, model = execute(tmp_path, profile, steps, profile.capabilities())
    assert control.applied
    assert results[0] == {"ok": "scope_recon"}
    assert results[1] == {"error": "capability_not_in_phase"}
    assert all("ok" in r for r in results[2:])
    assert ("basanos-mcp", "cpg_slice") in calls and ("basanos-mcp", "run_exploit_and_replay") in calls
    assert ("slither", "list_functions") in calls and ("joern", "backward_slice") in calls
    assert ("ghidra", "decompile_function") in calls and ("chora", "hunt_econ") in calls
    assert ("laplace", "load_bundle") in calls and ("modulo", "post_inbox_card") in calls
    assert len(model.heads) == 1  # byte-identical frozen prompt head across all phase transitions

    guard = PrefixGuard()
    head = {"system": next(iter(model.heads)), "tools": []}
    for msgs in model.calls:
        guard.check(head, msgs)
    assert guard.prefix_sha256 is not None

