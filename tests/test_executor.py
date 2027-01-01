import asyncio
import json
import time

import httpx
from praxis.executors.outcomes import OutcomeStatus
from praxis.executors.protocol import ExecutionRequest
from praxis.kernel.spec import ProcessSpec
from praxis.workspaces.local import LocalWorkspaces

from praxis_harness.executor import AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall

from conftest import requires_bwrap
from test_sandbox import _in_group

pytestmark = requires_bwrap


def setup(tmp_path, model, fence=None):
    workspaces = LocalWorkspaces(tmp_path / "ws")
    handle = workspaces.create("p")
    path = workspaces.path_for(handle, "p")
    fence = fence or Fence(1)
    executor = AgentExecutor(workspaces, fence, lambda request: model)
    request = ExecutionRequest("p", "a", ProcessSpec("write a file", "harness"), handle.workspace_id, path)
    return executor, request, path, fence


def call(name, **arguments):
    return ToolCall(f"c-{name}-{len(arguments)}", name, arguments)


def test_completes_with_workspace_tools(tmp_path):
    model = ScriptedModel([ModelTurn(tool_calls=(call("workspace_fs", op="write", path="out.txt", content="hi"),)),
                           ModelTurn(tool_calls=(call("workspace_exec", argv=["cat", "out.txt"]),)),
                           ModelTurn(text="done")])
    executor, request, path, _ = setup(tmp_path, model)

    async def go():
        assert (await executor.start(request)).applied
        return await executor.collect_result("a")
    outcome = asyncio.run(go())
    assert outcome.status == OutcomeStatus.COMPLETED and outcome.stdout == "done"
    assert (path / "out.txt").read_text() == "hi"
    assert json.loads(model.calls[2][-1]["content"])["stdout"] == "hi"
    assert executor.descriptor.features == {"cancel", "streaming", "isolation", "resource_reporting", "checkpoint", "restore"}


def test_fs_cannot_leave_the_workspace(tmp_path):
    model = ScriptedModel([ModelTurn(tool_calls=(call("workspace_fs", op="write", path="../escape", content="x"),)),
                           ModelTurn(text="done")])
    executor, request, path, _ = setup(tmp_path, model)

    async def go():
        await executor.start(request)
        return await executor.collect_result("a")
    asyncio.run(go())
    assert json.loads(model.calls[1][-1]["content"]) == {"error": "path_outside_workspace"}
    assert not (path.parent / "escape").exists()


def test_cancel_sigkills_sandbox_children_within_250ms(tmp_path):
    model = ScriptedModel([ModelTurn(tool_calls=(call("workspace_exec", argv=["sh", "-c", "sleep 30 & sleep 30"]),))])
    executor, request, _, _ = setup(tmp_path, model)

    async def go():
        await executor.start(request)
        sandbox = executor.sandboxes["a"]
        while not sandbox.running:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        leader = sandbox.running[0]
        start = time.monotonic()
        control = await executor.cancel("a")
        while any(_in_group(leader)):
            await asyncio.sleep(0.005)
        elapsed = time.monotonic() - start
        return control, elapsed, await executor.collect_result("a")
    control, elapsed, outcome = asyncio.run(go())
    assert control.applied and elapsed < 0.25
    assert outcome.status == OutcomeStatus.CANCELLED


class StreamingModel:
    """Holds an HTTP streaming response open, like a provider SSE stream."""

    def __init__(self, url):
        self.url = url
        self.streaming = asyncio.Event()

    async def complete(self, system, tools, messages):
        async with httpx.AsyncClient() as client:
            async with client.stream("GET", self.url) as response:
                async for _ in response.aiter_lines():
                    self.streaming.set()
        return ModelTurn(text="never")


def test_cancel_aborts_an_in_flight_model_stream_within_250ms(tmp_path):
    async def go():
        closed = asyncio.Event()

        async def handle(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n")
            try:
                while True:
                    writer.write(b"f\r\ndata: token\r\n\r\n\r\n")
                    await writer.drain()
                    await asyncio.sleep(0.02)
            except (ConnectionError, OSError):
                closed.set()
            finally:
                closed.set()
                writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        model = StreamingModel(f"http://127.0.0.1:{port}/stream")
        executor, request, _, _ = setup(tmp_path, model)
        await executor.start(request)
        await asyncio.wait_for(model.streaming.wait(), 5)
        start = time.monotonic()
        control = await executor.cancel("a")
        await asyncio.wait_for(closed.wait(), 1)
        elapsed = time.monotonic() - start
        outcome = await executor.collect_result("a")
        server.close()
        return control, elapsed, outcome
    control, elapsed, outcome = asyncio.run(go())
    assert control.applied and elapsed < 0.25
    assert outcome.status == OutcomeStatus.CANCELLED


class RevokingModel:
    """Writes once, then the registry fences the worker before the second write."""

    def __init__(self, fence):
        self.fence = fence
        self.turn = 0

    async def complete(self, system, tools, messages):
        self.turn += 1
        if self.turn == 1:
            return ModelTurn(tool_calls=(call("workspace_fs", op="write", path="a.txt", content="one"),))
        self.fence.revoke("stale_worker_generation")
        return ModelTurn(tool_calls=(call("workspace_fs", op="write", path="a.txt", content="two"),))


def test_a_fenced_worker_stops_writing_and_refuses_new_work(tmp_path):
    fence = Fence(1)
    executor, request, path, _ = setup(tmp_path, RevokingModel(fence), fence)

    async def go():
        await executor.start(request)
        outcome = await executor.collect_result("a")
        again = ExecutionRequest("p", "b", request.spec, request.workspace_id, request.workspace_path)
        return outcome, await executor.start(again)
    outcome, refused = asyncio.run(go())
    assert outcome.status == OutcomeStatus.PARTIAL and outcome.reason == "worker_fenced"
    assert (path / "a.txt").read_text() == "one"
    assert not refused.applied and refused.reason == "worker_fenced"


def test_a_fault_of_the_harness_is_named_without_its_secrets(tmp_path, monkeypatch, caplog):
    secret = "sk-" + "abcdefghijklmnopqrstuvwx"

    async def broken(self, name, arguments):
        raise LookupError("no grammar, " + secret)
    monkeypatch.setattr("praxis_harness.tools.WorkspaceTools.call", broken)
    executor, request, _, _ = setup(tmp_path, ScriptedModel([ModelTurn("", (call("workspace_fs", op="list", path="."),))]))

    async def go():
        assert (await executor.start(request)).applied
        return await executor.collect_result("a")
    outcome = asyncio.run(go())
    assert outcome.status == OutcomeStatus.UNAVAILABLE and outcome.retryable
    assert outcome.stderr.startswith("internal_error:LookupError: no grammar") and secret not in outcome.stderr
    assert "ended by an unexpected error" in caplog.text and "in broken" in caplog.text and secret not in caplog.text
