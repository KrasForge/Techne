"""TECHNE-207: a revoked lease ends everything within 250 ms."""

import asyncio
import time

import httpx
from praxis.executors.protocol import ExecutionRequest
from praxis.executors.remote import RemoteExecutor
from praxis.kernel.spec import ProcessSpec
from praxis.remote.asgi import WorkerApplication
from praxis.remote.heartbeat import Heartbeats, RegistryRPC
from praxis.remote.workers import WorkerRegistry
from praxis.storage.sqlite import SQLiteStore
from praxis.workspaces.local import LocalWorkspaces

from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall
from praxis_harness.worker import HarnessWorker

from conftest import ASGITransport, requires_bwrap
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
