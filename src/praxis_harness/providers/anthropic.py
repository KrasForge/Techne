"""Anthropic Messages API over raw SSE, with cache breakpoints on the frozen head and the newest message."""

import json
from dataclasses import replace
from typing import Any

from praxis_harness.model import ModelTurn
from praxis_harness.prefix import canonical
from praxis_harness.providers.base import ProviderError, StreamingModel, parse_calls, sse_events, turn

EPHEMERAL = {"type": "ephemeral"}
THINKING = ("thinking", "redacted_thinking")


def thoughts(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The thinking blocks of a turn. They travel in the signature of its first call, as in a tool loop they have to go back
    unchanged. The signature of another provider is none of ours."""
    try:
        blocks = json.loads(calls[0]["signature"])
    except (LookupError, ValueError):
        return []
    return [b for b in blocks if isinstance(b, dict) and b.get("type") in THINKING] if isinstance(blocks, list) else []


class AnthropicModel(StreamingModel):
    def __init__(self, model: str, api_key: str, *, base_url: str = "https://api.anthropic.com", **kwargs: Any):
        super().__init__(model, **kwargs)
        self.api_key = api_key
        self.url = base_url.rstrip("/") + "/v1/messages"

    def encode(self, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]]) -> tuple[Any, list[Any]]:
        head = {"model": self.model, "max_tokens": self.max_tokens,
                "system": [{"type": "text", "text": system, "cache_control": EPHEMERAL}],
                **({"tools": [{"name": t["name"], "description": t["description"], "input_schema": t["input_schema"]}
                              for t in tools]} if tools else {})}
        encoded: list[dict[str, Any]] = []
        for message in messages:
            role = message["role"]
            if role == "assistant":
                blocks: list[dict[str, Any]] = thoughts(message.get("tool_calls", []))
                blocks += [{"type": "text", "text": message["content"]}] if message["content"] else []
                blocks += [{"type": "tool_use", "id": c["call_id"], "name": c["name"], "input": c["arguments"]}
                           for c in message.get("tool_calls", [])]
                encoded.append({"role": "assistant", "content": blocks or [{"type": "text", "text": "."}]})
                continue
            block = ({"type": "tool_result", "tool_use_id": message["call_id"], "content": message["content"]}
                     if role == "tool" else {"type": "text", "text": message["content"]})
            if encoded and encoded[-1]["role"] == "user":
                encoded[-1]["content"].append(block)  # only ever the tail: it was never sent yet
            else:
                encoded.append({"role": "user", "content": [block]})
        if encoded:
            encoded[-1]["content"][-1] = {**encoded[-1]["content"][-1], "cache_control": EPHEMERAL}
        return head, encoded

    async def send(self, head: Any, messages: list[Any]) -> ModelTurn:
        body = canonical({**head, "messages": messages, "stream": True})
        headers = {"x-api-key": self.api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
        text: list[str] = []
        blocks: dict[int, dict[str, Any]] = {}
        usage: dict[str, int] = {}
        cut_off = False
        async for event, data in sse_events(self.client, self.url, headers, body, self.limits):
            payload = json.loads(data)
            kind = payload.get("type", event)
            if kind == "message_start":
                usage.update({k: v for k, v in payload["message"].get("usage", {}).items() if isinstance(v, int)})
            elif kind == "content_block_start":
                blocks[payload["index"]] = {**payload["content_block"], "json": []}
            elif kind == "content_block_delta":
                delta = payload["delta"]
                if delta["type"] == "text_delta":
                    text.append(delta["text"])
                elif delta["type"] == "input_json_delta":
                    blocks[payload["index"]]["json"].append(delta["partial_json"])
                elif delta["type"] == "thinking_delta":
                    blocks[payload["index"]]["thinking"] += delta["thinking"]
                elif delta["type"] == "signature_delta":
                    blocks[payload["index"]]["signature"] = delta["signature"]
            elif kind == "message_delta":
                cut_off = (payload.get("delta") or {}).get("stop_reason") == "max_tokens"
                usage.update({k: v for k, v in payload.get("usage", {}).items() if isinstance(v, int)})
            elif kind == "error":
                raise ProviderError("provider_stream_error:" + str(payload.get("error", {}).get("type")))
        raw = [(b["id"], b["name"], b["json"]) for _, b in sorted(blocks.items()) if b.get("type") == "tool_use"]
        calls = parse_calls(raw, cut_off)
        thought = [{k: v for k, v in b.items() if k != "json"} for _, b in sorted(blocks.items()) if b.get("type") in THINKING]
        if calls and thought:
            calls[0] = replace(calls[0], signature=canonical(thought).decode())
        return turn(text, calls, usage, cut_off)
