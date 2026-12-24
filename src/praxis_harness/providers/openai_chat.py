"""OpenAI-compatible Chat Completions over raw SSE: OpenAI, DeepSeek, vLLM, llama.cpp."""

import json
from typing import Any

from praxis_harness.model import ModelTurn
from praxis_harness.prefix import canonical
from praxis_harness.providers.base import ProviderError, StreamingModel, parse_calls, sse_events, turn


class OpenAIChatModel(StreamingModel):
    def __init__(self, model: str, api_key: str | None, *, base_url: str = "https://api.openai.com/v1",
                 max_tokens_field: str = "max_completion_tokens", **kwargs: Any):
        super().__init__(model, **kwargs)
        self.api_key = api_key
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.max_tokens_field = max_tokens_field

    def encode(self, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]]) -> tuple[Any, list[Any]]:
        head = {"model": self.model, self.max_tokens_field: self.max_tokens,
                **({"tools": [{"type": "function", "function": {
                    "name": t["name"], "description": t["description"], "parameters": t["input_schema"]}}
                    for t in tools]} if tools else {}),  # an empty list is refused
                "system": {"role": "system", "content": system}}
        encoded: list[dict[str, Any]] = []
        for message in messages:
            if message["role"] == "assistant":
                item: dict[str, Any] = {"role": "assistant", "content": message["content"] or None}
                if message.get("tool_calls"):
                    item["tool_calls"] = [{"id": c["call_id"], "type": "function", "function": {
                        "name": c["name"], "arguments": canonical(c["arguments"]).decode()}} for c in message["tool_calls"]]
                encoded.append(item)
            elif message["role"] == "tool":
                encoded.append({"role": "tool", "tool_call_id": message["call_id"], "content": message["content"]})
            else:
                encoded.append({"role": "user", "content": message["content"]})
        return head, encoded

    async def send(self, head: Any, messages: list[Any]) -> ModelTurn:
        body = {k: v for k, v in head.items() if k != "system"}
        body.update({"messages": [head["system"], *messages], "stream": True,
                     "stream_options": {"include_usage": True}})
        headers = {"content-type": "application/json"}
        if self.api_key:
            headers["authorization"] = f"Bearer {self.api_key}"
        text: list[str] = []
        calls: dict[int, dict[str, Any]] = {}
        usage: dict[str, int] = {}
        cut_off = False
        async for _, data in sse_events(self.client, self.url, headers, canonical(body), self.limits):
            if data == "[DONE]":
                break
            payload = json.loads(data)
            if "error" in payload:
                raise ProviderError("provider_stream_error:" + str(payload["error"].get("type", "unknown")))
            for choice in payload.get("choices") or []:
                cut_off = cut_off or choice.get("finish_reason") == "length"
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    text.append(delta["content"])
                for part in delta.get("tool_calls") or []:
                    slot = calls.setdefault(part["index"], {"id": "", "name": "", "arguments": []})
                    slot["id"] = part.get("id") or slot["id"]
                    function = part.get("function") or {}
                    slot["name"] = function.get("name") or slot["name"]
                    slot["arguments"].append(function.get("arguments") or "")
            if payload.get("usage"):
                usage = normalize_usage(payload["usage"])
        raw = [(c["id"], c["name"], c["arguments"]) for _, c in sorted(calls.items())]
        return turn(text, parse_calls(raw, cut_off), usage, cut_off)


def normalize_usage(raw: dict[str, Any]) -> dict[str, int]:
    prompt = int(raw.get("prompt_tokens") or 0)
    if "prompt_cache_hit_tokens" in raw:  # DeepSeek
        cached = int(raw["prompt_cache_hit_tokens"] or 0)
    else:
        cached = int((raw.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    return {"input_tokens": max(prompt - cached, 0), "output_tokens": int(raw.get("completion_tokens") or 0),
            "cache_read_input_tokens": cached, "cache_creation_input_tokens": 0}
