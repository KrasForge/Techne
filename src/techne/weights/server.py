"""Cancel-safe local inference server: OpenAI-compatible ``/v1/chat/completions`` over HTTP/SSE.

Techne drives it as an ordinary ``openai_chat`` provider. The model is served only after its
manifest's weights verify (MODEL-01). Each request holds one of ``defaults.slots`` decoding slots.
A client disconnect cancels the generation at once and frees its slot. A watcher on the ASGI
``receive`` channel sees the disconnect even while the server is streaming.

Backends:

- ``reference``: a deterministic, dependency-free backend. Its pinned weight file is a JSONL script
  of responses, chosen by how many assistant messages the request already contains. It streams
  4-character tokens with ``backend_options.token_delay_ms`` between them. Use it for fixtures,
  dry runs and the cancel and cache acceptance tests.
- ``llama_cpp`` / ``vllm``: a pinned local file served by an upstream ``llama-server`` or
  ``vllm serve`` at ``backend_options.upstream`` (loopback). Requests are proxied as streams and a
  client disconnect closes the upstream stream, which aborts its decoding slot. The upstream is
  started with the verified local path, never a model name it could download.
- ``onnx``: needs ``onnxruntime``. Without it the model is ``model_unavailable``.

Every backend reports prompt-cache usage as OpenAI ``prompt_tokens_details.cached_tokens``. For the
reference backend the server keeps a segment-level prefix (KV) cache bounded by
``defaults.kv_cache_tokens``.
"""

import asyncio
import contextlib
import hashlib
import json
import time
from collections import OrderedDict
from collections.abc import AsyncIterator
from typing import Any, Protocol

import httpx

from techne.contract import ContractError, canonical
from techne.weights.manifest import ModelManifest
from techne.weights.registry import verify

Receive = Any
Send = Any


def tokens(segment: bytes) -> int:
    """The reference tokenizer (``bytes4``): about one token per four UTF-8 bytes."""
    return len(segment) // 4 + 1


class PrefixCache:
    """Segment-level prefix cache. The prompt is the tool list followed by each message, and a
    request's cached tokens are those of the longest segment prefix already resident. Bounded LRU."""

    def __init__(self, capacity_tokens: int):
        self.capacity = capacity_tokens
        self.entries: OrderedDict[str, int] = OrderedDict()
        self.resident = 0

    def lookup_and_insert(self, segments: list[bytes]) -> tuple[int, int]:
        chain, total, cached, hit = hashlib.sha256(), 0, 0, True
        for segment in segments:
            chain.update(hashlib.sha256(segment).digest())
            key, size = chain.hexdigest(), tokens(segment)
            total += size
            if hit and key in self.entries:
                cached = total
                self.entries.move_to_end(key)
            else:
                hit = False
                if key not in self.entries:
                    self.entries[key] = size
                    self.resident += size
        while self.resident > self.capacity and self.entries:
            _, size = self.entries.popitem(last=False)
            self.resident -= size
        return total, cached


def prompt_segments(body: dict[str, Any]) -> list[bytes]:
    return [canonical(body.get("tools", []))] + [canonical(m) for m in body.get("messages", [])]


class Backend(Protocol):
    def generate(self, body: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """Yield OpenAI ``chat.completion.chunk`` objects, the last one carrying ``usage``."""
        ...  # pragma: no cover

    async def aclose(self) -> None: ...


def _chunk(delta: dict[str, Any], model: str) -> dict[str, Any]:
    return {"object": "chat.completion.chunk", "model": model, "choices": [{"index": 0, "delta": delta}]}


class ReferenceBackend:
    def __init__(self, manifest: ModelManifest):
        self.model = manifest.model_id
        self.delay = float(manifest.backend_options.get("token_delay_ms", 0)) / 1000
        self.script = [json.loads(line) for line in manifest.weight_path(manifest.weights[0]).read_text().splitlines()
                       if line.strip()]
        self.cache = PrefixCache(manifest.defaults["kv_cache_tokens"])

    async def generate(self, body: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        prompt, cached = self.cache.lookup_and_insert(prompt_segments(body))
        turn = sum(1 for m in body.get("messages", []) if m.get("role") == "assistant")
        step = self.script[turn] if turn < len(self.script) else {"text": "done"}
        produced = 0
        text = str(step.get("text", ""))
        for start in range(0, len(text), 4):
            if self.delay:
                await asyncio.sleep(self.delay)
            produced += 1
            yield _chunk({"content": text[start:start + 4]}, self.model)
        for index, call in enumerate(step.get("tool_calls", [])):
            arguments = json.dumps(call["arguments"], sort_keys=True)
            yield _chunk({"tool_calls": [{"index": index, "id": f"call-{turn}-{index}", "type": "function",
                                          "function": {"name": call["name"], "arguments": ""}}]}, self.model)
            for start in range(0, len(arguments), 4):
                if self.delay:
                    await asyncio.sleep(self.delay)
                produced += 1
                yield _chunk({"tool_calls": [{"index": index, "function": {"arguments": arguments[start:start + 4]}}]},
                             self.model)
        yield {"object": "chat.completion.chunk", "model": self.model, "choices": [],
               "usage": {"prompt_tokens": prompt, "completion_tokens": produced, "total_tokens": prompt + produced,
                         "prompt_tokens_details": {"cached_tokens": cached}}}

    async def aclose(self) -> None:
        return None


class UpstreamBackend:
    """Proxy to a loopback ``llama-server`` / ``vllm serve`` that was started on the verified file."""

    def __init__(self, manifest: ModelManifest, client: httpx.AsyncClient | None = None):
        upstream = manifest.backend_options.get("upstream")
        if not isinstance(upstream, str) or not upstream.startswith(("http://127.0.0.1", "http://localhost",
                                                                     "http://[::1]", "unix:")):
            raise ContractError("model_unavailable", "upstream must be a loopback llama-server/vLLM endpoint")
        self.url = upstream.rstrip("/") + "/v1/chat/completions"
        self.model = manifest.model_id
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(300, connect=5))

    async def generate(self, body: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        payload = {**body, "stream": True, "stream_options": {"include_usage": True}}
        async with self.client.stream("POST", self.url, json=payload) as response:  # closed on cancel
            if response.status_code != 200:
                raise ContractError("model_unavailable", f"upstream returned {response.status_code}")
            async for line in response.aiter_lines():
                if line.startswith("data:") and line[5:].strip() not in ("", "[DONE]"):
                    yield json.loads(line[5:])

    async def aclose(self) -> None:
        await self.client.aclose()


def build_backend(manifest: ModelManifest) -> Backend:
    """Verify the pinned weights, then build the backend. Never downloads, never falls back."""
    verify(manifest)
    if manifest.task != "chat":
        raise ContractError("model_unavailable", f"{manifest.model_id} is a {manifest.task} model")
    if manifest.backend == "reference":
        return ReferenceBackend(manifest)
    if manifest.backend in ("llama_cpp", "vllm"):
        return UpstreamBackend(manifest)
    try:
        import onnxruntime  # type: ignore[import-not-found]  # noqa: F401
    except ImportError:
        raise ContractError("model_unavailable", "the onnx backend requires onnxruntime") from None
    raise ContractError("model_unavailable", "onnx chat generation is not supported")


class InferenceServer:
    """ASGI app. ``GET /health``, ``GET /v1/models``, ``GET /v1/slots``, ``POST /v1/chat/completions``."""

    def __init__(self, manifest: ModelManifest, backend: Backend, *, bearer: str | None = None):
        self.manifest = manifest
        self.backend = backend
        self.bearer = bearer
        self.total = manifest.defaults["slots"]
        self.slots = asyncio.Semaphore(self.total)
        self.busy = 0
        self.released: list[float] = []

    async def __call__(self, scope: dict[str, Any], receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        path, method = scope["path"], scope["method"]
        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        if self.bearer is not None and headers.get(b"authorization", b"").decode() != f"Bearer {self.bearer}":
            return await self._json(send, 401, {"error": {"code": "unauthorized"}})
        if method == "GET" and path == "/health":
            return await self._json(send, 200, {"status": "ok", "model": self.manifest.model_id})
        if method == "GET" and path == "/v1/models":
            return await self._json(send, 200, {"object": "list", "data": [{"id": self.manifest.model_id,
                                                                             "object": "model"}]})
        if method == "GET" and path == "/v1/slots":
            return await self._json(send, 200, {"total": self.total, "busy": self.busy})
        if method != "POST" or path != "/v1/chat/completions":
            return await self._json(send, 404, {"error": {"code": "not_found"}})
        raw = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            raw.extend(message.get("body", b""))
            if not message.get("more_body"):
                break
        try:
            body = json.loads(raw)
            if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
                raise ValueError
        except ValueError:
            return await self._json(send, 400, {"error": {"code": "invalid_request"}})
        if body.get("model") not in (None, self.manifest.model_id):
            return await self._json(send, 404, {"error": {"code": "model_unavailable"}})
        await self.slots.acquire()
        self.busy += 1
        generation = asyncio.create_task(self._respond(body, send))
        watcher = asyncio.create_task(self._disconnected(receive))
        try:
            await asyncio.wait({generation, watcher}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (generation, watcher):
                task.cancel()
            for task in (generation, watcher):
                with contextlib.suppress(BaseException):
                    await task
            self.busy -= 1
            self.released.append(time.monotonic())
            self.slots.release()

    @staticmethod
    async def _disconnected(receive: Receive) -> None:
        while (await receive())["type"] != "http.disconnect":
            pass

    async def _respond(self, body: dict[str, Any], send: Send) -> None:
        stream = body.get("stream", False) is True
        if stream:
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/event-stream"), (b"cache-control", b"no-store")]})
        chunks = []
        try:
            async for chunk in self.backend.generate(body):
                if stream:
                    await send({"type": "http.response.body", "body": b"data: " + json.dumps(chunk).encode() + b"\n\n",
                                "more_body": True})
                else:
                    chunks.append(chunk)
        except ContractError as exc:
            if not stream:
                return await self._json(send, 503, {"error": {"code": exc.code}})
            await send({"type": "http.response.body", "body": b"data: " + json.dumps(
                {"error": {"type": exc.code}}).encode() + b"\n\n", "more_body": True})
        if stream:
            await send({"type": "http.response.body", "body": b"data: [DONE]\n\n"})
            return
        await self._json(send, 200, _aggregate(chunks, self.manifest.model_id))

    @staticmethod
    async def _json(send: Send, status: int, payload: dict[str, Any]) -> None:
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": json.dumps(payload).encode()})


def _aggregate(chunks: list[dict[str, Any]], model: str) -> dict[str, Any]:
    text: list[str] = []
    calls: dict[int, dict[str, Any]] = {}
    usage: dict[str, Any] = {}
    for chunk in chunks:
        usage = chunk.get("usage") or usage
        for choice in chunk.get("choices", []):
            delta = choice.get("delta", {})
            text.append(delta.get("content") or "")
            for part in delta.get("tool_calls", []):
                slot = calls.setdefault(part["index"], {"id": "", "type": "function",
                                                        "function": {"name": "", "arguments": ""}})
                slot["id"] = part.get("id") or slot["id"]
                slot["function"]["name"] = part.get("function", {}).get("name") or slot["function"]["name"]
                slot["function"]["arguments"] += part.get("function", {}).get("arguments") or ""
    message: dict[str, Any] = {"role": "assistant", "content": "".join(text) or None}
    if calls:
        message["tool_calls"] = [calls[i] for i in sorted(calls)]
    return {"object": "chat.completion", "model": model, "choices": [{"index": 0, "message": message}], "usage": usage}


async def serve(manifest: ModelManifest, host: str = "127.0.0.1", port: int = 8000, bearer: str | None = None) -> None:
    import uvicorn

    if host not in ("127.0.0.1", "::1", "localhost") and bearer is None:
        raise ContractError("unauthenticated_listener", "a non-loopback listener requires a bearer token")
    backend = build_backend(manifest)
    server = InferenceServer(manifest, backend, bearer=bearer)
    try:
        await uvicorn.Server(uvicorn.Config(server, host=host, port=port, lifespan="off", server_header=False)).serve()
    finally:
        await backend.aclose()
