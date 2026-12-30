"""Bounded SSE streaming over httpx; cancellation closes the connection immediately."""

import json
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from typing import Any

import httpx

from praxis_harness.model import ModelTurn, ToolCall
from praxis_harness.prefix import PrefixGuard
from praxis_harness.tracing import TracedClient

USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


class ProviderError(RuntimeError):
    def __init__(self, code: str, status: int | None = None):
        self.code = code
        self.status = status
        super().__init__(code if status is None else f"{code} ({status})")


class QuotaParked(Exception):
    """No subscription has room before ``wake_at`` (epoch seconds). The run waits for it; it has not failed."""

    def __init__(self, wake_at: float, pool: str, window: str):
        self.wake_at, self.pool, self.window = wake_at, pool, window
        super().__init__("quota_parked")


@dataclass(frozen=True)
class Limits:
    connect_s: float = 10.0
    read_s: float = 120.0
    max_bytes: int = 32 * 1024 * 1024
    max_events: int = 200_000


async def sse_events(client: httpx.AsyncClient, url: str, headers: dict[str, str], body: bytes,
                     limits: Limits) -> AsyncIterator[tuple[str, str]]:
    """Yield ``(event, data)`` pairs. Leaving the iterator early (or cancellation) closes the stream."""
    received = events = 0
    async with client.stream("POST", url, headers=headers, content=body,
                             timeout=httpx.Timeout(limits.read_s, connect=limits.connect_s)) as response:
        if response.status_code != 200:
            raw = await response.aread()
            raise ProviderError("provider_http_error:" + raw[:200].decode(errors="replace"), response.status_code)
        event, data = "message", list[str]()
        async for line in response.aiter_lines():
            received += len(line) + 1
            if received > limits.max_bytes:
                raise ProviderError("provider_stream_too_large")
            if line == "":
                if data:
                    events += 1
                    if events > limits.max_events:
                        raise ProviderError("provider_stream_too_many_events")
                    yield event, "\n".join(data)
                event, data = "message", []
            elif line.startswith(":"):
                continue
            elif line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].removeprefix(" "))
        if data:
            yield event, "\n".join(data)


class StreamingModel:
    """Shared request lifecycle: encode, assert the frozen prefix, stream, decode into a ModelTurn."""

    def __init__(self, model: str, *, client: httpx.AsyncClient | None = None, limits: Limits = Limits(),
                 max_tokens: int = 4096):
        self.model = model
        self.client = client or TracedClient(forward=False, follow_redirects=False)
        self.limits = limits
        self.max_tokens = max_tokens
        self.guard = PrefixGuard()

    def encode(self, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]]) -> tuple[Any, list[Any]]:
        raise NotImplementedError

    def prime(self, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]]) -> str:
        """Seed the guard from a restored transcript without sending it (HARNESS-05 resume). Every
        later request must then extend these exact bytes, so the provider's cached prefix still hits."""
        head, encoded = self.encode(system, tools, messages)
        self.guard.check(head, encoded)
        assert self.guard.prefix_sha256 is not None
        return self.guard.prefix_sha256

    async def complete(self, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]]) -> ModelTurn:
        head, encoded = self.encode(system, tools, messages)
        self.guard.check(head, encoded)  # fail closed before any byte leaves
        return await self.send(head, encoded)

    async def send(self, head: Any, messages: list[Any]) -> ModelTurn:
        raise NotImplementedError


def parse_calls(raw: Iterable[tuple[str, str, list[str]]], cut_off: bool) -> list[ToolCall]:
    """Tool calls from their streamed JSON. The output limit can end a turn inside a call: that one is dropped."""
    calls = []
    for call_id, name, parts in raw:
        try:
            calls.append(ToolCall(call_id, name, json.loads("".join(parts) or "{}")))
        except json.JSONDecodeError:
            if not cut_off:
                raise
    return calls


def turn(text: list[str], calls: list[ToolCall], usage: dict[str, int], cut_off: bool = False) -> ModelTurn:
    return ModelTurn("".join(text), tuple(calls), {k: int(usage.get(k, 0)) for k in USAGE_KEYS}, cut_off)
