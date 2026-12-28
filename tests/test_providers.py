import asyncio
import json

import pytest

from praxis_harness.providers.anthropic import AnthropicModel
from praxis_harness.providers.gemini import GeminiModel
from praxis_harness.providers.openai_chat import OpenAIChatModel
from praxis_harness.tools import TOOL_SCHEMAS

from sse_server import SSEServer, anthropic_stream

USER = [{"role": "user", "content": "do it"}]


def run(coro):
    return asyncio.run(coro)


def test_anthropic_parses_text_tool_calls_and_cache_usage():
    async def go():
        stream = anthropic_stream("Let me look.", ("workspace_fs", "toolu_1", {"op": "list", "path": "."}),
                                  {"input_tokens": 12, "cache_read_input_tokens": 3000, "cache_creation_input_tokens": 40})
        async with SSEServer([stream]) as server:
            model = AnthropicModel("claude-sonnet-5-5", "k", base_url=server.url)
            turn = await model.complete("SYS", TOOL_SCHEMAS, USER)
            return turn, server.bodies[0]
    turn, body = run(go())
    assert turn.text == "Let me look."
    assert [(c.call_id, c.name, c.arguments) for c in turn.tool_calls] == [("toolu_1", "workspace_fs", {"op": "list", "path": "."})]
    assert turn.usage == {"input_tokens": 12, "output_tokens": 7, "cache_read_input_tokens": 3000,
                          "cache_creation_input_tokens": 40}
    assert body["stream"] is True and body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert body["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}


def test_anthropic_gets_its_thinking_back_in_a_tool_loop():
    """Current Claude models always think, and want the blocks of a turn back, unchanged, with the results of its tools."""
    def block(index, start, *deltas):
        return [("content_block_start", {"type": "content_block_start", "index": index, "content_block": start}),
                *(("content_block_delta", {"type": "content_block_delta", "index": index, "delta": d}) for d in deltas)]
    stream = [("message_start", {"type": "message_start", "message": {"usage": {"input_tokens": 1}}}),
              *block(0, {"type": "thinking", "thinking": "", "signature": ""}, {"type": "thinking_delta", "thinking": ""},
                     {"type": "signature_delta", "signature": "EqQB"}),
              *block(1, {"type": "redacted_thinking", "data": "xyz"}),
              *block(2, {"type": "text", "text": ""}, {"type": "text_delta", "text": "Looking."}),
              *block(3, {"type": "tool_use", "id": "t1", "name": "workspace_fs", "input": {}},
                     {"type": "input_json_delta", "partial_json": '{"op": "list"}'}),
              ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 3}})]

    async def go():
        async with SSEServer([stream, anthropic_stream("done", None, {}), anthropic_stream("done", None, {})]) as server:
            model = AnthropicModel("claude-sonnet-5-6", "k", base_url=server.url)
            turn = await model.complete("SYS", TOOL_SCHEMAS, USER)
            for signature in (turn.tool_calls[0].signature, "of-another-provider"):
                call = {"call_id": "t1", "name": "workspace_fs", "arguments": {"op": "list"}, "signature": signature}
                model = AnthropicModel("claude-sonnet-5-6", "k", base_url=server.url)
                await model.complete("SYS", TOOL_SCHEMAS, [*USER, {"role": "assistant", "content": turn.text, "tool_calls": [call]},
                                                           {"role": "tool", "call_id": "t1", "name": "workspace_fs", "content": "a"}])
            return server.bodies
    bodies = run(go())
    assert bodies[1]["messages"][1]["content"] == [
        {"type": "thinking", "thinking": "", "signature": "EqQB"}, {"type": "redacted_thinking", "data": "xyz"},
        {"type": "text", "text": "Looking."}, {"type": "tool_use", "id": "t1", "name": "workspace_fs", "input": {"op": "list"}}]
    assert [b["type"] for b in bodies[2]["messages"][1]["content"]] == ["text", "tool_use"]


def test_openai_chat_parses_tool_call_deltas_and_both_cache_dialects():
    def chunk(**delta):
        return ("message", {"choices": [{"index": 0, "delta": delta}]})
    openai_stream = [chunk(content="ok "), chunk(tool_calls=[{"index": 0, "id": "call_1", "function": {"name": "workspace_exec", "arguments": '{"argv"'}}]),
                     chunk(tool_calls=[{"index": 0, "function": {"arguments": ': ["ls"]}'}}]),
                     ("message", {"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 9,
                                                           "prompt_tokens_details": {"cached_tokens": 900}}}),
                     ("message", "[DONE]")]
    deepseek_stream = [chunk(content="hi"),
                       ("message", {"choices": [], "usage": {"prompt_tokens": 500, "completion_tokens": 2,
                                                             "prompt_cache_hit_tokens": 450, "prompt_cache_miss_tokens": 50}}),
                       ("message", "[DONE]")]

    async def go():
        async with SSEServer([openai_stream, deepseek_stream]) as server:
            first = await OpenAIChatModel("gpt-x", "k", base_url=server.url).complete("SYS", TOOL_SCHEMAS, USER)
            second = await OpenAIChatModel("deepseek-chat", "k", base_url=server.url,
                                           max_tokens_field="max_tokens").complete("SYS", TOOL_SCHEMAS, USER)
            return first, second, server.bodies
    first, second, bodies = run(go())
    assert first.text == "ok " and first.tool_calls[0].arguments == {"argv": ["ls"]}
    assert first.usage["cache_read_input_tokens"] == 900 and first.usage["input_tokens"] == 100
    assert second.usage["cache_read_input_tokens"] == 450 and second.usage["input_tokens"] == 50
    assert bodies[0]["messages"][0] == {"role": "system", "content": "SYS"}
    assert bodies[0]["stream_options"] == {"include_usage": True} and "max_tokens" in bodies[1]


def test_gemini_parses_function_calls_and_cached_content():
    stream = [("message", {"candidates": [{"content": {"parts": [{"text": "Reading."},
                                                                 {"functionCall": {"name": "workspace_fs", "args": {"op": "read", "path": "a"}}}]}}],
                           "usageMetadata": {"promptTokenCount": 2000, "cachedContentTokenCount": 1800,
                                             "candidatesTokenCount": 5, "thoughtsTokenCount": 40}})]

    async def go():
        async with SSEServer([stream]) as server:
            turn = await GeminiModel("gemini-x", "k", base_url=server.url).complete("SYS", TOOL_SCHEMAS, USER)
            return turn, server.bodies[0]
    turn, body = run(go())
    assert turn.text == "Reading." and turn.tool_calls[0].arguments == {"op": "read", "path": "a"}
    assert turn.usage == {"input_tokens": 200, "output_tokens": 45, "cache_read_input_tokens": 1800,
                          "cache_creation_input_tokens": 0}  # thinking is output too
    assert body["systemInstruction"] == {"parts": [{"text": "SYS"}]}


def test_every_adapter_reports_the_output_limit_and_drops_a_half_call():
    def chat(reason, arguments):
        return [("message", {"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "id": "c", "function": {"name": "workspace_exec", "arguments": arguments}}]}}]}),
                ("message", {"choices": [{"index": 0, "delta": {}, "finish_reason": reason}]}), ("message", "[DONE]")]
    claude = [("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "t", "name": "workspace_exec"}}),
              ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"ar'}}),
              ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}, "usage": {"output_tokens": 7}})]
    gemini = [("message", {"candidates": [{"content": {"parts": [{"text": "so"}]}, "finishReason": "MAX_TOKENS"}]})]

    async def go():
        async with SSEServer([chat("length", '{"ar'), claude, gemini, chat("tool_calls", "{}")]) as server:
            models = [OpenAIChatModel("m", "k", base_url=server.url), AnthropicModel("m", "k", base_url=server.url),
                      GeminiModel("m", "k", base_url=server.url), OpenAIChatModel("m", "k", base_url=server.url)]
            return [await model.complete("SYS", TOOL_SCHEMAS, USER) for model in models]
    *cut, whole = run(go())
    assert all(turn.cut_off and not turn.tool_calls for turn in cut)
    assert not whole.cut_off and len(whole.tool_calls) == 1


@pytest.mark.parametrize("factory", [lambda url: AnthropicModel("m", "k", base_url=url),
                                     lambda url: OpenAIChatModel("m", "k", base_url=url),
                                     lambda url: GeminiModel("m", "k", base_url=url)])
def test_every_adapter_encodes_history_append_only(factory):
    model = factory("http://127.0.0.1:9")
    history = [{"role": "user", "content": "go"}]
    turns = [{"role": "assistant", "content": "", "tool_calls": [{"call_id": "1", "name": "workspace_fs", "arguments": {"op": "list", "path": "."}}]},
             {"role": "tool", "call_id": "1", "name": "workspace_fs", "content": json.dumps(["a"])},
             {"role": "assistant", "content": "next", "tool_calls": [{"call_id": "2", "name": "workspace_exec", "arguments": {"argv": ["ls"]}}]},
             {"role": "tool", "call_id": "2", "name": "workspace_exec", "content": "{}"}]
    for step in range(0, len(turns), 2):
        history = history + turns[step:step + 2]
        head, encoded = model.encode("SYS", TOOL_SCHEMAS, history)
        model.guard.check(head, encoded)  # raises on any non-append change
