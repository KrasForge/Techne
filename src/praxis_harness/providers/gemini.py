"""Gemini streamGenerateContent over raw SSE; implicit caching reports cachedContentTokenCount."""

import json
from typing import Any

from praxis_harness.model import ModelTurn, ToolCall
from praxis_harness.prefix import canonical
from praxis_harness.providers.base import ProviderError, StreamingModel, sse_events, turn


class GeminiModel(StreamingModel):
    def __init__(self, model: str, api_key: str, *,
                 base_url: str = "https://generativelanguage.googleapis.com", **kwargs: Any):
        super().__init__(model, **kwargs)
        self.api_key = api_key
        self.url = f"{base_url.rstrip('/')}/v1beta/models/{model}:streamGenerateContent?alt=sse"
        self.calls = 0

    def encode(self, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]]) -> tuple[Any, list[Any]]:
        head = {"systemInstruction": {"parts": [{"text": system}]},
                **({"tools": [{"functionDeclarations": [
                    {"name": t["name"], "description": t["description"], "parametersJsonSchema": t["input_schema"]}
                    for t in tools]}]} if tools else {}),
                "generationConfig": {"maxOutputTokens": self.max_tokens}}
        encoded: list[dict[str, Any]] = []
        for message in messages:
            if message["role"] == "assistant":
                parts: list[dict[str, Any]] = [{"text": message["content"]}] if message["content"] else []
                # Gemini 3 and later refuse a call that comes back without the signature it was sent with.
                parts += [{"functionCall": {"id": c["call_id"], "name": c["name"], "args": c["arguments"]},
                           **({"thoughtSignature": c["signature"]} if c.get("signature") else {})}
                          for c in message.get("tool_calls", [])]
                encoded.append({"role": "model", "parts": parts or [{"text": "."}]})
                continue
            part = ({"functionResponse": {"id": message["call_id"], "name": message["name"],
                                          "response": {"content": message["content"]}}}
                    if message["role"] == "tool" else {"text": message["content"]})
            if encoded and encoded[-1]["role"] == "user":
                encoded[-1]["parts"].append(part)
            else:
                encoded.append({"role": "user", "parts": [part]})
        return head, encoded

    async def send(self, head: Any, messages: list[Any]) -> ModelTurn:
        self.calls += 1
        headers = {"x-goog-api-key": self.api_key, "content-type": "application/json"}
        text: list[str] = []
        calls: list[ToolCall] = []
        usage: dict[str, int] = {}
        cut_off = False
        async for _, data in sse_events(self.client, self.url, headers, canonical({**head, "contents": messages}),
                                        self.limits):
            payload = json.loads(data)
            if "error" in payload:
                raise ProviderError("provider_stream_error:" + str(payload["error"].get("status", "unknown")))
            for candidate in payload.get("candidates") or []:
                cut_off = cut_off or candidate.get("finishReason") == "MAX_TOKENS"
                for part in (candidate.get("content") or {}).get("parts") or []:
                    if "text" in part and not part.get("thought"):
                        text.append(part["text"])
                    if "functionCall" in part:
                        call = part["functionCall"]
                        calls.append(ToolCall(call.get("id") or f"g{self.calls}-{len(calls)}", call["name"],
                                              call.get("args") or {}, part.get("thoughtSignature") or ""))
            meta = payload.get("usageMetadata")
            if meta:
                cached = int(meta.get("cachedContentTokenCount") or 0)
                usage = {"input_tokens": max(int(meta.get("promptTokenCount") or 0) - cached, 0),
                         # Thinking is billed as output, but counted apart.
                         "output_tokens": int(meta.get("candidatesTokenCount") or 0)
                         + int(meta.get("thoughtsTokenCount") or 0),
                         "cache_read_input_tokens": cached, "cache_creation_input_tokens": 0}
        return turn(text, calls, usage, cut_off)
