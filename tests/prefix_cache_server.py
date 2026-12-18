"""OpenAI-compatible SSE server with a real prefix cache, for cache-ratio assertions.

The prompt is the tool list followed by each message, every one canonical JSON. A request's cached
tokens are those of the longest segment prefix any earlier request already sent, like a provider's
prefix (KV) cache. Tokens are approximated as bytes / 4. Responses follow a script: ``("tool",
name, arguments)`` or ``("text", content)``.
"""

import asyncio
import hashlib
import json


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def tokens(segment: bytes) -> int:
    return len(segment) // 4 + 1


class PrefixCacheServer:
    def __init__(self, script):
        self.script = list(script)
        self.bodies = []
        self.usages = []
        self.seen: set[str] = set()
        self.server = None

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc):
        self.server.close()

    def _usage(self, body):
        segments = [_canonical(body.get("tools", []))] + [_canonical(m) for m in body["messages"]]
        chain, cached, total = hashlib.sha256(), 0, 0
        hit = True
        for segment in segments:
            chain.update(hashlib.sha256(segment).digest())
            key = chain.hexdigest()
            total += tokens(segment)
            if hit and key in self.seen:
                cached = total
            else:
                hit = False
            self.seen.add(key)
        return {"prompt_tokens": total, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": cached}}

    async def _handle(self, reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        length = next(int(line.split(b":")[1]) for line in head.split(b"\r\n") if line.lower().startswith(b"content-length"))
        body = json.loads(await reader.readexactly(length))
        self.bodies.append(body)
        usage = self._usage(body)
        self.usages.append(usage)
        step = self.script.pop(0) if self.script else ("text", "done")
        if step[0] == "tool":
            delta = {"tool_calls": [{"index": 0, "id": f"c{len(self.bodies)}", "type": "function",
                                     "function": {"name": step[1], "arguments": json.dumps(step[2])}}]}
        else:
            delta = {"content": step[1]}
        chunks = [{"choices": [{"index": 0, "delta": delta}]}, {"choices": [], "usage": usage}]
        payload = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks).encode() + b"data: [DONE]\n\n"
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ncontent-length: "
                     + str(len(payload)).encode() + b"\r\nconnection: close\r\n\r\n" + payload)
        await writer.drain()
        writer.close()


def cached_ratio(usages):
    prompt = sum(u["prompt_tokens"] for u in usages)
    return sum(u["prompt_tokens_details"]["cached_tokens"] for u in usages) / prompt
