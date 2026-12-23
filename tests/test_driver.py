import asyncio

from praxis.executors.outcomes import OutcomeStatus
from praxis.executors.protocol import ExecutionRequest
from praxis.kernel.spec import ProcessSpec
from praxis.workspaces.local import LocalWorkspaces

from praxis_harness.executor import AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.prefix import canonical
from praxis_harness.providers.anthropic import AnthropicModel
from praxis_harness.providers.gemini import GeminiModel

from conftest import requires_bwrap
from sse_server import SSEServer, anthropic_stream

pytestmark = requires_bwrap


def strip(value):
    if isinstance(value, dict):
        return {k: strip(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [strip(v) for v in value]
    return value


def run_executor(tmp_path, model):
    workspaces = LocalWorkspaces(tmp_path / "ws")
    handle = workspaces.create("p")
    path = workspaces.path_for(handle, "p")
    executor = AgentExecutor(workspaces, Fence(1), lambda request: model)
    request = ExecutionRequest("p", "a", ProcessSpec("write and check a file", "harness"), handle.workspace_id, path)

    async def go():
        assert (await executor.start(request)).applied
        return await executor.collect_result("a")
    return executor, asyncio.run(go()), path


def test_multi_turn_requests_are_byte_identical_prefixes_with_cache_usage(tmp_path):
    def usage(read):
        return {"input_tokens": 20, "cache_read_input_tokens": read, "cache_creation_input_tokens": 30}
    streams = [anthropic_stream(tool=("workspace_fs", "t1", {"op": "write", "path": "a.txt", "content": "x"}), usage=usage(0)),
               anthropic_stream(tool=("workspace_exec", "t2", {"argv": ["cat", "a.txt"]}), usage=usage(900)),
               anthropic_stream(tool=("workspace_fs", "t3", {"op": "hash", "path": "a.txt"}), usage=usage(1000)),
               anthropic_stream("done", usage=usage(1100))]

    async def serve():
        async with SSEServer(streams) as server:
            model = AnthropicModel("claude-sonnet-5-5", "k", base_url=server.url)
            loop = asyncio.get_running_loop()
            executor, outcome, path = await loop.run_in_executor(None, run_executor, tmp_path, model)
            return executor, outcome, path, server.bodies, model.guard.prefix_sha256
    executor, outcome, path, bodies, prefix = asyncio.run(serve())
    assert outcome.status == OutcomeStatus.COMPLETED and outcome.stdout == "done"
    assert (path / "a.txt").read_text() == "x" and len(bodies) == 4
    heads = {canonical(strip({k: b[k] for k in ("system", "tools", "model", "max_tokens")})) for b in bodies}
    assert len(heads) == 1                                                  # frozen head every turn
    for before, after in zip(bodies, bodies[1:]):                          # append-only transcript
        assert strip(after["messages"][:len(before["messages"])]) == strip(before["messages"])
        assert after["messages"][len(before["messages"])]["role"] == "assistant"
    assert executor.cache_summary("a") == {"input_tokens": 80, "output_tokens": 28,
                                           "cache_read_input_tokens": 3000, "cache_creation_input_tokens": 120}
    assert len(prefix) == 64


def test_gemini_gets_every_call_back_with_its_id_and_signature(tmp_path):
    """Gemini 3 and later answer 400 when the first call of a step comes back without its thoughtSignature."""
    def step(*parts):
        return [("message", {"candidates": [{"content": {"parts": list(parts)}}]})]

    def call(call_id, name, args, signature=None):
        return {"functionCall": {"id": call_id, "name": name, "args": args},
                **({"thoughtSignature": signature} if signature else {})}
    first = [call("c1", "workspace_fs", {"op": "write", "path": "a.txt", "content": "x"}, "c2lnLTE="),
             call("c2", "workspace_fs", {"op": "list", "path": "."})]       # parallel: only the first one is signed
    second = [call("c3", "workspace_exec", {"argv": ["cat", "a.txt"]}, "c2lnLTI=")]

    async def serve():
        async with SSEServer([step(*first), step(*second), step({"text": "done"})]) as server:
            model = GeminiModel("gemini-x", "k", base_url=server.url)
            _, outcome, _ = await asyncio.get_running_loop().run_in_executor(None, run_executor, tmp_path, model)
            return outcome, server.bodies
    outcome, bodies = asyncio.run(serve())
    assert outcome.status == OutcomeStatus.COMPLETED and outcome.stdout == "done"
    contents = bodies[-1]["contents"]
    assert [c["role"] for c in contents] == ["user", "model", "user", "model", "user"]
    assert contents[1]["parts"] == first and contents[3]["parts"] == second
    assert [[p["functionResponse"]["id"] for p in contents[i]["parts"]] for i in (2, 4)] == [["c1", "c2"], ["c3"]]


class MutatingModel(AnthropicModel):
    """Re-renders an earlier message on turn 2 (e.g. a timestamp in the first user message)."""

    def encode(self, system, tools, messages):
        head, encoded = super().encode(system, tools, messages)
        if len(messages) > 1:
            encoded[0] = {"role": "user", "content": [{"type": "text", "text": "objective, clock=12:01"}]}
        return head, encoded


def test_a_mutated_prefix_fails_closed_before_the_request_is_sent(tmp_path):
    streams = [anthropic_stream(tool=("workspace_fs", "t1", {"op": "list", "path": "."})), anthropic_stream("never")]

    async def serve():
        async with SSEServer(streams) as server:
            model = MutatingModel("claude-sonnet-5-5", "k", base_url=server.url)
            loop = asyncio.get_running_loop()
            _, outcome, _ = await loop.run_in_executor(None, run_executor, tmp_path, model)
            return outcome, len(server.bodies)
    outcome, sent = asyncio.run(serve())
    assert outcome.status == OutcomeStatus.FAILED and outcome.reason == "prompt_prefix_mutated"
    assert outcome.stderr == "message_0"
    assert sent == 1
