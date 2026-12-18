"""HARNESS-05: checkpointable runs and live mid-flight steering."""

import asyncio
import json
import os
import signal
import sys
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

from praxis_harness import executor as executor_module
from praxis_harness.checkpoint import CheckpointError, CheckpointStore, RunSnapshot, workspace_digest
from praxis_harness.executor import AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall
from praxis_harness.providers.openai_chat import OpenAIChatModel
from praxis_harness.worker import HarnessWorker

from conftest import ASGITransport, requires_bwrap
from prefix_cache_server import PrefixCacheServer, cached_ratio

FIXTURES = Path(__file__).parent / "fixtures"


def registry(tmp_path):
    store = SQLiteStore(tmp_path / "kernel.db")
    workers = WorkerRegistry(store, lambda credential, worker_id: "operator" if credential == "Bearer reg" else None)
    heartbeats = Heartbeats(workers)
    return workers, heartbeats, ASGITransport(WorkerApplication(RegistryRPC(heartbeats)), "reg")


class SlowModel(ScriptedModel):
    async def complete(self, system, tools, messages):
        await asyncio.sleep(0.05)
        return await super().complete(system, tools, messages)


def write(n):
    return ModelTurn(tool_calls=(ToolCall(f"c{n}", "workspace_fs",
                                          {"op": "write", "path": f"notes/{n}.txt", "content": str(n)}),))


def local(tmp_path, model, store_path=None):
    workspaces = LocalWorkspaces(tmp_path / "ws")
    handle = workspaces.create("p")
    path = workspaces.path_for(handle, "p")
    store = CheckpointStore(SQLiteStore(store_path or tmp_path / "harness.db"))
    executor = AgentExecutor(workspaces, Fence(1), lambda request: model, checkpoints=store)
    return executor, workspaces, handle, path, store


def request(handle, path, attempt="a", resume=False):
    metadata = {"harness": {"resume": True}} if resume else {}
    return ExecutionRequest("p", attempt, ProcessSpec("write notes", "harness", metadata=metadata),
                            handle.workspace_id, path)


def test_snapshot_is_closed_and_tamper_evident(tmp_path):
    (tmp_path / "f.txt").write_text("x")
    snapshot = RunSnapshot("p", 3, "a" * 64, ({"role": "user", "content": "go"},), workspace_digest(tmp_path), 2)
    assert RunSnapshot.from_bytes(snapshot.to_bytes()) == snapshot
    data = json.loads(snapshot.to_bytes())
    for mutation in ({**data, "extra": 1}, {**data, "messages": [{"role": "user", "content": "edited"}]},
                     {**data, "pending_tool_calls": [{"call_id": "x"}]}, {**data, "schema_version": 2}):
        with pytest.raises(CheckpointError) as caught:
            RunSnapshot.from_bytes(json.dumps(mutation).encode())
        assert caught.value.code == "checkpoint_integrity_failed"


@requires_bwrap
def test_pause_lands_on_a_turn_boundary_and_resume_continues_from_it(tmp_path):
    first = SlowModel([write(1), write(2), write(3)])
    executor, _, handle, path, store = local(tmp_path, first)

    async def run_until_paused():
        assert (await executor.start(request(handle, path))).applied
        while len(first.calls) < 2:
            await asyncio.sleep(0.001)
        result = await executor.checkpoint("a")               # Praxis checkpoint: pause at the boundary
        return result, await executor.collect_result("a")
    result, outcome = asyncio.run(run_until_paused())
    assert result.control.applied and result.checkpoint is not None
    assert outcome.status == OutcomeStatus.PARTIAL and outcome.reason == "harness_paused"
    turn = json.loads(outcome.stdout)["turn"]
    assert turn == len(first.calls) and store.load("p").turn == turn
    assert sorted(p.name for p in (path / "notes").iterdir()) == [f"{n}.txt" for n in range(1, turn + 1)]

    second = ScriptedModel([write(n) for n in range(turn + 1, 5)] + [ModelTurn(text="all notes written")])
    resumed = AgentExecutor(executor.workspaces, Fence(2), lambda request: second, checkpoints=store)

    async def resume():
        assert (await resumed.restore(request(handle, path, "b"), result.checkpoint)).reason == "restored"
        return await resumed.collect_result("b")
    outcome = asyncio.run(resume())
    assert outcome.status == OutcomeStatus.COMPLETED and outcome.stdout == "all notes written"
    checkpointed = list(RunSnapshot.from_bytes(result.checkpoint.payload).messages)
    assert second.primed == [checkpointed] and second.calls[0] == checkpointed
    # The first resumed request extends the last paused request by exactly turn N's assistant + tool messages.
    assert second.calls[0][:len(first.calls[-1])] == first.calls[-1]
    assert [m["role"] for m in second.calls[0][len(first.calls[-1]):]] == ["assistant", "tool"]


@requires_bwrap
def test_resume_fails_closed_on_a_changed_head_or_workspace_before_any_model_request(tmp_path, monkeypatch):
    first = SlowModel([write(1), write(2)])
    executor, _, handle, path, store = local(tmp_path, first)

    async def pause():
        await executor.start(request(handle, path))
        while not first.calls:
            await asyncio.sleep(0.001)
        executor.pause("a")
        return await executor.collect_result("a")
    assert asyncio.run(pause()).reason == "harness_paused"

    def attempt(name):
        model = ScriptedModel([ModelTurn(text="never")])
        resumed = AgentExecutor(executor.workspaces, Fence(2), lambda request: model, checkpoints=store)
        control = asyncio.run(resumed.start(request(handle, path, name, resume=True)))
        return control, model

    (path / "notes" / "1.txt").write_text("edited while paused")
    control, model = attempt("b")
    assert (control.applied, control.reason) == (False, "checkpoint_integrity_failed") and model.calls == []
    (path / "notes" / "1.txt").write_text("1")

    monkeypatch.setattr(executor_module, "SYSTEM_PROMPT", executor_module.SYSTEM_PROMPT + " (upgraded)")
    control, model = attempt("c")
    assert (control.applied, control.reason) == (False, "checkpoint_integrity_failed") and model.calls == []
    monkeypatch.undo()

    control, model = attempt("d")
    assert control.reason == "restored"


def worker_with(tmp_path, transport, model_for):
    return HarnessWorker("harness-1", tmp_path / "worker", transport, "kernel", model_for,
                         heartbeat_seconds=0.05, lease_seconds=1)


def kernel_side(tmp_path, registered, app, attempt="a", resume=False, handle=None):
    controller = LocalWorkspaces(tmp_path / "controller")
    handle = handle or controller.create("p")
    path = controller.path_for(handle, "p")
    adapter = RemoteExecutor(registered, "harness", controller, ASGITransport(app, "kernel"),
                             features=frozenset({"cancel"}))
    metadata = {"harness": {"resume": True}} if resume else {}
    return adapter, ExecutionRequest("p", attempt, ProcessSpec("write notes", "remote", metadata=metadata),
                                     handle.workspace_id, path), path


@requires_bwrap
def test_a_steer_during_a_tool_call_lands_on_the_next_turn_without_touching_prior_bytes(tmp_path):
    model = ScriptedModel([ModelTurn(text="checking", tool_calls=(ToolCall("1", "workspace_exec",
                                                                             {"argv": ["sleep", "0.4"]}),)),
                           ModelTurn(text="followed the guidance")])
    _, heartbeats, transport = registry(tmp_path)
    worker = worker_with(tmp_path, transport, lambda request: model)

    async def go():
        registered = await worker.register()
        assert await worker.heartbeat()
        adapter, req, _ = kernel_side(tmp_path, registered, worker.app())
        await adapter.start(req)
        while not (worker.executor.sandboxes.get("a") and worker.executor.sandboxes["a"].running):
            await asyncio.sleep(0.005)
        reply = await ASGITransport(worker.app(), "kernel").request("POST", "/v1/worker/steer", {
            "process_id": "p", "generation": registered.generation, "message": "cite only 2024+ sources"})
        return reply, await adapter.collect_result("a")
    reply, outcome = asyncio.run(go())
    assert reply["accepted"] and reply["lands"] == "next_turn_boundary"
    assert outcome.status == OutcomeStatus.COMPLETED
    before, after = model.calls
    assert after[:len(before)] == before                       # no prior transcript byte changed
    assert [m["role"] for m in after[len(before):]] == ["assistant", "tool", "user"]
    assert json.loads(after[-1]["content"]) == {"steering": "cite only 2024+ sources"}
    assert json.loads(after[-2]["content"])["exit_code"] == 0   # the tool call finished undisturbed
    features = heartbeats.available()["harness-1"].executors[0].features
    assert {"checkpoint", "restore"} <= features


@requires_bwrap
def test_steering_from_an_unauthorized_or_superseded_generation_is_fenced(tmp_path):
    gate = asyncio.Event()

    class Waiting:
        async def complete(self, system, tools, messages):
            await gate.wait()
            return ModelTurn(text="done")

    _, _, transport = registry(tmp_path)
    old = worker_with(tmp_path, transport, lambda request: Waiting())

    async def go():
        stale = await old.register()
        adapter, req, _ = kernel_side(tmp_path, stale, old.app())
        await adapter.start(req)
        while old.executor.running_attempt("p") is None:
            await asyncio.sleep(0.005)
        body = {"process_id": "p", "generation": stale.generation, "message": "hi"}
        codes = []
        for token, payload in (("wrong", body), ("kernel", {**body, "generation": stale.generation + 1})):
            try:
                await ASGITransport(old.app(), token).request("POST", "/v1/worker/steer", payload)
            except TransportError as exc:
                codes.append((exc.status, str(exc)))
        replacement = await worker_with(tmp_path, transport, lambda request: None).register()
        assert replacement.generation == stale.generation + 1
        assert not await old.heartbeat()                        # registry supersedes the old generation
        try:
            await ASGITransport(old.app(), "kernel").request("POST", "/v1/worker/steer", body)
        except TransportError as exc:
            codes.append((exc.status, str(exc)))
        gate.set()
        return codes
    codes = asyncio.run(go())
    assert [status for status, _ in codes] == [403, 409, 409]
    assert all("worker_fenced" in message for _, message in codes)


@requires_bwrap
def test_pause_sigkill_restart_resume_keeps_the_exact_turn_and_the_prompt_cache(tmp_path):
    turns = 12
    script = [("tool", "workspace_fs", {"op": "write", "path": f"notes/{n}.txt", "content": f"note {n}"})
              for n in range(1, turns + 1)] + [("text", "twelve notes written")]

    async def go():
        async with PrefixCacheServer(script) as server:
            child = await asyncio.create_subprocess_exec(
                sys.executable, str(FIXTURES / "pause_worker.py"), str(tmp_path), server.url, "5",
                stdout=asyncio.subprocess.PIPE, cwd=str(Path(__file__).parent))
            line = await asyncio.wait_for(child.stdout.readline(), 60)
            os.kill(child.pid, signal.SIGKILL)                  # no cleanup: the worker just dies
            await child.wait()
            paused = json.loads(line)
            before = len(server.bodies)

            _, _, transport = registry(tmp_path)
            worker = worker_with(tmp_path, transport,
                                 lambda request: OpenAIChatModel("local-model", None, base_url=server.url))
            registered = await worker.register()                 # replace_generation: gen 1 -> 2
            handle = WorkspaceHandle(paused["workspace_id"], "p", "local")
            adapter, req, path = kernel_side(tmp_path, registered, worker.app(), "a2", resume=True, handle=handle)
            assert (await adapter.start(req)).applied
            outcome = await adapter.collect_result("a2")
            return paused, registered, outcome, before, server, path
    paused, registered, outcome, before, server, path = asyncio.run(go())
    assert (paused["status"], paused["reason"]) == ("partial", "harness_paused") and paused["generation"] == 1
    assert registered.generation == 2
    n = json.loads(paused["stdout"])["turn"]
    assert n == before >= 5                                      # paused exactly at turn N's boundary
    assert outcome.status == OutcomeStatus.COMPLETED and outcome.stdout == "twelve notes written"
    assert len(server.bodies) == turns + 1                        # no turn repeated or skipped
    resumed_first = server.bodies[n]["messages"]
    assert resumed_first[:len(server.bodies[n - 1]["messages"])] == server.bodies[n - 1]["messages"]
    assert [m["role"] for m in resumed_first[len(server.bodies[n - 1]["messages"]):]] == ["assistant", "tool"]
    assert sorted(p.name for p in (path / "notes").iterdir()) == sorted(f"{i}.txt" for i in range(1, turns + 1))
    resumed = server.usages[n:]
    assert cached_ratio(resumed) >= 0.85 and cached_ratio(server.usages) >= 0.85
    assert resumed[0]["prompt_tokens_details"]["cached_tokens"] > 0.85 * resumed[0]["prompt_tokens"]
