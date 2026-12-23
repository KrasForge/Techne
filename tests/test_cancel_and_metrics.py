"""TECHNE-207 and TECHNE-210: revocation ends everything within 250 ms; metrics and a drain that drops nothing."""

import asyncio
import json
import time

import httpx
import pytest
from praxis.executors.outcomes import OutcomeStatus
from praxis.executors.protocol import ExecutionRequest
from praxis.executors.remote import RemoteExecutor
from praxis.kernel.spec import ProcessSpec
from praxis.remote.asgi import WorkerApplication
from praxis.remote.heartbeat import Heartbeats, RegistryRPC
from praxis.remote.workers import WorkerRegistry
from praxis.storage.sqlite import SQLiteStore
from praxis.workspaces.local import LocalWorkspaces

from praxis_harness.metrics import HarnessMetrics, OTLPExporter
from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall
from praxis_harness.providers.openai_chat import OpenAIChatModel
from praxis_harness.routing import Price
from praxis_harness.worker import HarnessWorker

from conftest import ASGITransport, requires_bwrap
from prefix_cache_server import PrefixCacheServer
from test_sandbox import _in_group

pytestmark = requires_bwrap


def kernel(tmp_path, model_for, **options):
    store = SQLiteStore(tmp_path / "kernel.db")
    workers = WorkerRegistry(store, lambda credential, worker_id: "operator" if credential == "Bearer reg" else None)
    transport = ASGITransport(WorkerApplication(RegistryRPC(Heartbeats(workers))), "reg")
    return transport, HarnessWorker("harness-1", tmp_path / "worker", transport, "kernel", model_for,
                                    **{"heartbeat_seconds": 0.05, "lease_seconds": 5, **options})


def dispatch(tmp_path, registered, app, name, objective="work"):
    controller = LocalWorkspaces(tmp_path / f"controller-{name}")
    handle = controller.create(name)
    adapter = RemoteExecutor(registered, "harness", controller, ASGITransport(app, "kernel"), features=frozenset({"cancel"}))
    return adapter, ExecutionRequest(name, f"a-{name}", ProcessSpec(objective, "remote"), handle.workspace_id,
                                     controller.path_for(handle, name))


class Streaming:
    def __init__(self, url):
        self.url, self.open = url, asyncio.Event()

    async def complete(self, system, tools, messages):
        async with httpx.AsyncClient() as client, client.stream("GET", self.url) as response:
            async for _ in response.aiter_lines():
                self.open.set()
        return ModelTurn(text="never")


def test_a_revoked_lease_ends_a_model_stream_and_a_compiler_within_250_ms(tmp_path):
    """25 workers one after the other, each with one attempt streaming and one compiling, fenced by the registry."""
    async def once(n, url, closed):
        base = tmp_path / str(n)
        base.mkdir()
        stream = Streaming(url)
        # A compiler driver with children of its own, which ignore a polite signal.
        build = ScriptedModel([ModelTurn(tool_calls=(ToolCall("1", "workspace_exec", {"argv": [
            "sh", "-c", "trap '' TERM; (trap '' TERM; while :; do :; done) & sleep 30 & wait"]}),))])
        transport, old = kernel(base, lambda request: stream if request.spec.objective == "stream" else build, capacity=2)
        registered = await old.register()
        assert await old.heartbeat()
        for name in ("stream", "compile"):
            adapter, request = dispatch(base, registered, old.app(), name, name)
            assert (await adapter.start(request)).applied
        await asyncio.wait_for(stream.open.wait(), 5)
        while not (box := old.executor.sandboxes.get("a-compile")) or not box.running:
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.05)
        leader = box.running[0]
        assert any(_in_group(leader))
        new = HarnessWorker("harness-1", base / "worker", transport, "kernel", lambda request: None)
        await new.register()                     # the old generation is stale from here on
        gone = closed.qsize()
        begin = time.monotonic()
        assert not await old.heartbeat()         # 409, the way a worker learns of it
        while any(_in_group(leader)) or closed.qsize() == gone:
            await asyncio.sleep(0.001)
            assert time.monotonic() - begin < 5
        elapsed = time.monotonic() - begin
        outcomes = [await old.executor.collect_result(f"a-{name}") for name in ("stream", "compile")]
        assert {o.reason for o in outcomes} == {"worker_fenced"}
        return elapsed

    async def go():
        closed = asyncio.Queue()

        async def tokens(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n")
            ended = asyncio.create_task(reader.read())
            while not ended.done():
                writer.write(b"f\r\ndata: token\r\n\r\n\r\n")
                await asyncio.wait([ended], timeout=0.01)
            closed.put_nowait(None)
            writer.close()
        server = await asyncio.start_server(tokens, "127.0.0.1", 0)
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/"
        times = sorted([await once(n, url, closed) for n in range(25)])
        server.close()
        return times
    times = asyncio.run(go())
    assert times[-1] < 0.25, times  # with 25 samples the p99 is the maximum


def test_a_multi_turn_suite_reaches_the_cache_ratio_and_the_metrics_say_so(tmp_path):
    """Three 12-turn runs with real tool results against a provider that caches by prefix."""
    script = [("tool", "workspace_exec", {"argv": ["seq", str(100 * n), str(100 * n + 400)]}) for n in range(1, 12)]

    async def go():
        async with PrefixCacheServer([*script, ("text", "done")] * 3) as server:
            _, worker = kernel(tmp_path, lambda request: OpenAIChatModel("m", None, base_url=server.url),
                               prices={"OpenAIChatModel": Price(input=2.0, output=10.0, cache_read=0.2)})
            registered = await worker.register()
            await worker.heartbeat()
            for n in range(3):
                adapter, request = dispatch(tmp_path, registered, worker.app(), f"p{n}")
                await adapter.start(request)
                assert (await adapter.collect_result(f"a-p{n}")).status == OutcomeStatus.COMPLETED
            absent = worker.render_metrics()
            generation = registered.generation
            for process, approved in (("p0", True), ("p0", True), ("p1", False)):
                status, _ = worker.steer({"process_id": process, "generation": generation, "action": "verdict",
                                          "approved": approved}, "Bearer kernel")
                assert status == 200
            sent = []

            async def send(message):
                sent.append(message)
            await worker.app()({"type": "http", "method": "GET", "path": "/metrics", "headers": []}, None, send)
            return absent, sent, worker.metrics
    absent, sent, metrics = asyncio.run(go())
    assert sent[0]["status"] == 200
    values = {line.split()[0]: float(line.split()[1]) for line in sent[1]["body"].decode().splitlines() if line[0] != "#"}
    assert values["techne_prompt_cache_hit_ratio"] >= 0.85
    assert values["techne_turns_total"] == 36 and values["techne_runs_open"] == 0
    assert values["techne_verified_commits_total"] == 1  # reported twice, counted once
    assert values["techne_cost_usd_per_verified_commit"] == values["techne_cost_usd_total"] > 0
    assert "techne_cost_usd_per_verified_commit" not in absent
    otlp = {m["name"]: m for m in metrics.to_otlp("techne")["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]}
    assert otlp["techne_turns_total"]["sum"]["dataPoints"][0]["asDouble"] == 36 and "gauge" in otlp["techne_prompt_cache_hit_ratio"]


def test_metrics_are_pushed_once_more_at_the_end_and_a_dead_collector_does_no_harm():
    async def go():
        got = []

        async def collector(reader, writer):
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            length = next(int(x.split(":")[1]) for x in head.lower().split("\r\n") if x.startswith("content-length"))
            got.append((head.split()[1], json.loads(await reader.readexactly(length))))
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\n{}")
            await writer.drain()
            writer.close()
        server = await asyncio.start_server(collector, "127.0.0.1", 0)
        metrics = HarnessMetrics()
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        exporter = OTLPExporter.from_environment(metrics, {"OTEL_EXPORTER_OTLP_ENDPOINT": url})
        exporter.start()
        metrics.spilled(5000)
        await exporter.aclose()
        server.close()
        await server.wait_closed()
        await exporter.push()
        assert exporter.failing and OTLPExporter.from_environment(metrics, {}) is None
        return got
    (path, body), = asyncio.run(go())
    metrics = body["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
    assert path == "/v1/metrics"
    assert [m["sum"]["dataPoints"][0]["asDouble"] for m in metrics if m["name"] == "techne_spill_bytes_saved_total"] == [5000]


@pytest.mark.parametrize("window", [10.0, 0.2])
def test_scaling_down_drops_no_run(tmp_path, window):
    """Four runs are under way at SIGTERM. Each result reaches the kernel: finished, or paused when time is short."""
    class Slow(ScriptedModel):
        async def complete(self, system, tools, messages):
            await asyncio.sleep(0.15)
            return await super().complete(system, tools, messages)

    def model_for(request):
        return Slow([ModelTurn(tool_calls=(ToolCall(f"{n}", "workspace_exec", {"argv": ["sh", "-c", f"echo {n} >> out"]}),))
                     for n in range(4)] + [ModelTurn(text="done")])
    _, worker = kernel(tmp_path, model_for, capacity=4)

    async def go():
        registered = await worker.register()
        worker.start_heartbeats()
        runs = [dispatch(tmp_path, registered, worker.app(), f"p{n}") for n in range(4)]
        for adapter, request in runs:
            assert (await adapter.start(request)).applied
        collected = [asyncio.create_task(adapter.collect_result(request.attempt_id)) for adapter, request in runs]
        await asyncio.sleep(0.1)
        drained = asyncio.create_task(worker.drain(window))
        await asyncio.sleep(0.05)
        assert worker.capabilities().capacity == 0 and "techne_draining 1" in worker.render_metrics()
        outcomes = await asyncio.gather(*collected)
        if window > 1:                           # the kernel approves what was finished; nobody waits for a paused run
            await asyncio.gather(*(adapter.report_verdict(request.attempt_id, True) for adapter, request in runs))
        complete = await asyncio.wait_for(drained, 5)
        await worker.stop()
        return complete, outcomes, [request.workspace_path for _, request in runs]
    complete, outcomes, paths = asyncio.run(go())
    assert complete and {o.reason for o in outcomes} == {"harness_completed" if window > 1 else "harness_paused"}
    for outcome, path in zip(outcomes, paths):
        done = 4 if window > 1 else json.loads(outcome.stdout)["turn"]
        assert (path / "out").read_text().split() == [str(n) for n in range(done)] and done >= 1
