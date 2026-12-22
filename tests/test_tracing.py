"""One trace from the dispatch to the MCP server; none of it reaches a model provider."""

import asyncio
import json

import httpx
import pytest
import uvicorn
from praxis.observability import spans
from praxis_harness.authority import GrantView
from praxis_harness.bridge import Bridge, Connector
from praxis_harness.fence import Fence
from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall
from praxis_harness.providers.openai_chat import OpenAIChatModel
from praxis_harness.tracing import TracedClient
from praxis_harness.worker import HarnessWorker

from conftest import requires_bwrap
from test_worker import kernel_side, registry

TRACE, CALLER = "4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7"
CONTEXT = spans.SpanContext(TRACE, CALLER)


@pytest.fixture
def collected(monkeypatch):
    found = []
    monkeypatch.setattr(spans, "_exporter", type("Collected", (), {"add": staticmethod(found.append)}))
    return found


def remote(headers):
    """A real MCP server that notes the headers of each request."""
    from mcp.server.fastmcp import FastMCP
    server = FastMCP("remote", stateless_http=True)

    @server.tool()
    def double(number: int) -> dict:
        return {"result": number * 2}
    app = server.streamable_http_app()

    async def noting(scope, receive, send):
        if scope["type"] == "http":
            headers.append(dict(scope["headers"]))
        await app(scope, receive, send)
    return uvicorn.Server(uvicorn.Config(noting, host="127.0.0.1", port=0, log_level="error"))


async def started(server):
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    return task, f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/mcp"


@requires_bwrap
def test_an_mcp_call_of_a_run_belongs_to_its_dispatch(tmp_path, collected):
    headers = []
    model = ScriptedModel([ModelTurn(tool_calls=(ToolCall("1", "invoke_capability", {
        "server": "remote", "tool": "double", "arguments": {"number": 21}}),)), ModelTurn(text="private answer")])

    async def go():
        server = remote(headers)
        task, url = await started(server)
        _, _, transport = registry(tmp_path)
        worker = HarnessWorker("harness-1", tmp_path / "worker", transport, "kernel", lambda request: model,
                               heartbeat_seconds=0.05, lease_seconds=5,
                               connectors={"remote": Connector("remote", "http", url=url)})
        registered = await worker.register()
        app = worker.app()

        async def dispatched(scope, receive, send):   # what Praxis' transport adds, to the dispatch only
            body = (await receive())["body"]
            if json.loads(body)["operation"] == "dispatch":
                scope["headers"] = [*scope["headers"], (b"traceparent", CONTEXT.traceparent.encode())]

            async def again():
                return {"type": "http.request", "body": body}
            await app(scope, again, send)
        adapter, request, _ = kernel_side(tmp_path, registered, dispatched)
        adapter.authority_view = lambda process: ()
        monkey = GrantView(({"resource": "executor", "actions": ["execute"], "scope": "mcp:remote"},))
        original = GrantView.from_json
        GrantView.from_json = classmethod(lambda cls, raw: monkey)
        try:
            await adapter.start(request)
            outcome = await adapter.collect_result("a")
        finally:
            GrantView.from_json = original
        server.should_exit = True
        await task
        return outcome
    assert asyncio.run(go()).status.value == "completed"
    assert "42" in model.calls[1][-1]["content"]
    dispatch, *calls = sorted(collected, key=lambda s: s.kind)
    assert (dispatch.name, dispatch.context.trace_id, dispatch.parent_id) == ("POST /v1/worker", TRACE, CALLER)
    assert calls and all(s.parent_id == dispatch.context.span_id and s.context.trace_id == TRACE for s in calls)
    assert {h[b"traceparent"].decode() for h in headers} == {s.context.traceparent for s in calls}
    assert "private" not in json.dumps([s.to_otlp() for s in collected])


def test_a_bridge_outside_a_trace_sends_no_header(tmp_path, collected):
    headers = []

    async def go():
        server = remote(headers)
        task, url = await started(server)
        bridge = Bridge({"remote": Connector("remote", "http", url=url)},
                        GrantView(({"resource": "executor", "actions": ["execute"], "scope": "*"},)), tmp_path, Fence(1))
        await bridge.invoke("remote", "double", {"number": 1})
        await bridge.aclose()
        server.should_exit = True
        await task
    asyncio.run(go())
    assert headers and not any(b"traceparent" in h for h in headers) and not collected


def test_a_proxy_from_the_environment_still_applies(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.test:3128")
    assert len(TracedClient(forward=False)._mounts) == len(httpx.AsyncClient()._mounts) == 1


def test_a_model_request_gets_a_span_but_the_provider_no_trace(collected):
    seen = []

    def provider(request):
        seen.append(request)
        return httpx.Response(200, text='data: {"choices": [{"delta": {"content": "hi"}}]}\n\ndata: [DONE]\n\n')
    model = OpenAIChatModel("m", "key-material", client=TracedClient(
        forward=False, transport=httpx.MockTransport(provider)))

    async def go():
        with spans._span("run", spans.SERVER, CONTEXT, {}):
            await model.complete("private system", [], [{"role": "user", "content": "private prompt"}])
    asyncio.run(go())
    assert "traceparent" not in seen[0].headers
    client = collected[0]
    assert client.context.trace_id == TRACE and client.attributes["server.address"] == "api.openai.com"
    exported = json.dumps(client.to_otlp())
    assert "private" not in exported and "key-material" not in exported
