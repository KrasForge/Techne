"""Praxis tells the worker what it made of a result; the worker counts verified commits and what they cost."""

import asyncio

import pytest
from praxis.kernel.authority import Authority
from praxis.kernel.lifecycle import State
from praxis.kernel.runtime import Kernel
from praxis.kernel.spec import ProcessSpec
from praxis.remote.asgi import WorkerApplication
from praxis.remote.heartbeat import Heartbeats, RegistryRPC
from praxis.remote.placement import DistributedScheduler, WorkerPlacement, WorkerPlacementPolicy
from praxis.remote.workers import WorkerError, WorkerRegistry
from praxis.storage.sqlite import SQLiteStore
from praxis.transport.http import TransportError
from praxis.workspaces.local import LocalWorkspaces

from praxis_harness import worker as worker_module
from praxis_harness.model import ModelTurn, ScriptedModel
from praxis_harness.routing import Price
from praxis_harness.worker import WORKER_FEATURES, HarnessWorker

from conftest import ASGITransport, requires_bwrap
from test_cancel_and_metrics import dispatch

pytestmark = requires_bwrap


class OlderRegistry(RegistryRPC):
    """A Praxis from before the feature: it refuses the question, and a heartbeat that offers the feature."""

    async def rpc(self, data, credential):
        if data["operation"] == "features":
            raise WorkerError("unsupported_registry_operation")
        if data["operation"] == "heartbeat" and "verdict" in data["capabilities"]["features"]:
            raise WorkerError("invalid_worker_features")
        return await super().rpc(data, credential)


def setup(tmp_path, registry=RegistryRPC):
    store = SQLiteStore(tmp_path / "kernel.db")
    heartbeats = Heartbeats(WorkerRegistry(store, lambda credential, worker_id: "operator"), ttl_seconds=60)
    worker = HarnessWorker("harness-1", tmp_path / "worker", ASGITransport(WorkerApplication(registry(heartbeats)), "reg"),
                           "kernel", lambda request: ScriptedModel([ModelTurn(text="done", usage={"input_tokens": 1_000_000})]),
                           heartbeat_seconds=0.05, lease_seconds=5, prices={"ScriptedModel": Price(input=2.0, output=10.0)})
    kernel = Kernel(store, LocalWorkspaces(tmp_path / "controller"), {},
                    authority=Authority(execution_defaults=frozenset({"harness"})))
    return heartbeats, worker, kernel


def run(tmp_path, contracts, registry=RegistryRPC):
    heartbeats, worker, kernel = setup(tmp_path, registry)

    async def go():
        await worker.register()
        assert await worker.heartbeat()
        scheduler = DistributedScheduler(kernel, WorkerPlacement(heartbeats), lambda w: ASGITransport(worker.app(), "kernel"))
        states = []
        for contract in contracts:
            process = kernel.create(ProcessSpec("work", "harness", contract=contract))
            await scheduler.run(process.process_id, WorkerPlacementPolicy("harness"))
            states.append(process.state)
        return states
    return worker, asyncio.run(go())


def test_only_runs_the_kernel_approved_count_and_all_of_them_cost(tmp_path):
    worker, states = run(tmp_path, [{}, {"required_outputs": ["never-written"]}])
    assert states == [State.COMPLETED, State.FAILED]
    values = worker.metrics.values()
    assert values["techne_verified_commits_total"] == 1
    assert values["techne_cost_usd_per_verified_commit"] == values["techne_cost_usd_total"] == 4.0


def test_an_older_kernel_is_not_offered_the_feature_and_runs_as_before(tmp_path):
    worker, states = run(tmp_path, [{}], OlderRegistry)
    assert states == [State.COMPLETED] and worker.features == WORKER_FEATURES and not worker.fence.revoked
    assert "techne_cost_usd_per_verified_commit" not in worker.metrics.values()


def test_an_unreachable_kernel_is_not_taken_for_an_older_one(tmp_path):
    _, worker, _ = setup(tmp_path)
    request = worker.registry.request

    async def flaky(method, path, body=None):
        if body["operation"] == "features":
            raise TransportError("transport_unavailable")
        return await request(method, path, body)
    worker.registry.request = flaky
    with pytest.raises(TransportError):
        asyncio.run(worker.register())


def test_a_verdict_that_never_comes_holds_a_drain_only_for_a_while(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_module, "VERDICT_WAIT_S", 0.3)
    _, worker, _ = setup(tmp_path)

    async def go():
        registered = await worker.register()
        worker.start_heartbeats()
        adapter, request = dispatch(tmp_path, registered, worker.app(), "p")
        await adapter.start(request)
        await adapter.collect_result(request.attempt_id)
        assert worker.node.expects_verdict()
        complete = await asyncio.wait_for(worker.drain(30), 5)
        await worker.stop()
        return complete
    assert asyncio.run(go()) and not worker.node.expects_verdict()
