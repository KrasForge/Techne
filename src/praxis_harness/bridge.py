"""Authority-filtered MCP meta-bridge: discovery, invocation and a workspace spill for large results.

Downstream servers (Noesis, Modulo, Laplace, audit-core, ...) are configured connectors. The model
never sees their schemas up front: it discovers compact rows, asks for one schema on demand, and
invokes by name. Every invocation is checked against the kernel's grant view before a connection
opens. Results over ``SPILL_BYTES`` are written to a content-addressed file in the staging
Workspace and replaced by a handle, so they never enter the transcript inline.
"""

import hashlib
import json
import re
import ssl
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client
from mcp.shared._httpx_utils import McpHttpClientFactory

from praxis_harness.authority import GrantView
from praxis_harness.fence import Fence
from praxis_harness.tls import ClientTLS
from praxis_harness.tracing import TracedClient

SPILL_BYTES = 2048
SPILL_DIR = ".praxis/artifacts"  # under .praxis/: kept out of canonical publication by Praxis
MAX_ROWS = 8


class BridgeError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Connector:
    """One downstream MCP server. ``discovery`` is ``catalog`` (a noesis-catalog with
    ``catalog_search``/``catalog_schema``), ``live`` (search its own ``tools/list``) or ``none``."""

    name: str
    transport: str
    url: str | None = None
    command: tuple[str, ...] = ()
    bearer: str | None = None
    discovery: str = "live"
    ca_file: str | None = None  # private CA and client certificate for mutual TLS
    client_certfile: str | None = None
    client_keyfile: str | None = None

    def __post_init__(self) -> None:
        if (self.client_certfile is None) != (self.client_keyfile is None):
            raise ValueError(f"connector {self.name}: client_certfile and client_keyfile go together")
        if self.tls_files and not (self.url or "").startswith("https://"):
            raise ValueError(f"connector {self.name}: TLS files need an https url")
        if self.transport not in ("http", "stdio"):
            raise ValueError(f"connector {self.name}: transport must be http or stdio")
        if self.transport == "http" and not self.url:
            raise ValueError(f"connector {self.name}: url required")
        if self.transport == "stdio" and not self.command:
            raise ValueError(f"connector {self.name}: command required")
        if self.discovery not in ("catalog", "live", "none"):
            raise ValueError(f"connector {self.name}: discovery must be catalog, live or none")

    @property
    def tls_files(self) -> tuple[str, ...]:
        return tuple(f for f in (self.ca_file, self.client_certfile, self.client_keyfile) if f)


def _terms(query: str) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9]+", query.lower()) if len(t) > 1]


def http_client_factory(connector: Connector) -> McpHttpClientFactory:
    """The MCP SDK's own settings, plus the connector's certificates as they are now, and a span per request."""
    def create(headers: dict[str, str] | None = None, timeout: httpx.Timeout | None = None,
               auth: httpx.Auth | None = None) -> httpx.AsyncClient:
        verify: ssl.SSLContext | bool = True
        if connector.tls_files:
            verify = ClientTLS(connector.ca_file, connector.client_certfile, connector.client_keyfile).context()
        return TracedClient(forward=True, headers=headers, timeout=timeout or httpx.Timeout(30.0, read=300.0),
                            auth=auth, verify=verify)
    return create


def schema_summary(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: type(v).__name__ for k, v in list(value.items())[:20]}
    if isinstance(value, list):
        first = value[0] if value else None
        return {"list": len(value), "item": schema_summary(first) if isinstance(first, dict) else type(first).__name__}
    return type(value).__name__


def spill(workspace: Path, fence: Fence, payload: Any) -> Any:
    """Return ``payload`` itself if small, else write it under ``.praxis/artifacts/`` and return a handle."""
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    if len(raw) <= SPILL_BYTES:
        return payload
    digest = hashlib.sha256(raw).hexdigest()
    relative = f"{SPILL_DIR}/{digest}.json"
    fence.check()
    target = workspace / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    return {"path": relative, "sha256": digest, "byte_size": len(raw), "schema_summary": schema_summary(payload),
            "head_preview": raw[:400].decode(errors="replace")}


class Bridge:
    """Per-attempt MCP sessions. Open lazily, close with ``aclose`` (same task)."""

    def __init__(self, connectors: dict[str, Connector], grants: GrantView, workspace: Path, fence: Fence):
        self.connectors = connectors
        self.grants = grants
        self.workspace = workspace
        self.fence = fence
        self.stack = AsyncExitStack()
        self.sessions: dict[str, ClientSession] = {}
        self.tool_lists: dict[str, list[Any]] = {}

    async def aclose(self) -> None:
        await self.stack.aclose()

    async def _session(self, name: str) -> ClientSession:
        if name in self.sessions:
            return self.sessions[name]
        connector = self.connectors.get(name)
        if connector is None:
            raise BridgeError("unknown_server")
        if connector.transport == "http":
            assert connector.url is not None
            headers = {"Authorization": f"Bearer {connector.bearer}"} if connector.bearer else None
            read, write, _ = await self.stack.enter_async_context(streamablehttp_client(
                connector.url, headers=headers, httpx_client_factory=http_client_factory(connector)))
        else:
            params = StdioServerParameters(command=connector.command[0], args=list(connector.command[1:]))
            read, write = await self.stack.enter_async_context(stdio_client(params))
        session = await self.stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        self.sessions[name] = session
        return session

    async def _call(self, server: str, tool: str, arguments: dict[str, Any]) -> Any:
        result = await (await self._session(server)).call_tool(tool, arguments)
        if result.structuredContent is not None:
            payload: Any = result.structuredContent
        else:
            text = "".join(getattr(part, "text", "") for part in result.content)
            try:
                payload = json.loads(text)
            except ValueError:
                payload = text
        return {"error": payload} if result.isError else payload

    async def _tools(self, server: str) -> list[Any]:
        if server not in self.tool_lists:
            self.tool_lists[server] = list((await (await self._session(server)).list_tools()).tools)
        return self.tool_lists[server]

    async def invoke(self, server: Any, tool: Any, arguments: Any) -> Any:
        if not isinstance(server, str) or not isinstance(tool, str) or not isinstance(arguments, dict):
            raise BridgeError("invalid_invocation")
        if not self.grants.allows_tool(server, tool):
            raise BridgeError("capability_not_granted")  # rejected before any connection opens
        if server not in self.connectors:
            raise BridgeError("unknown_server")
        self.fence.check()
        return spill(self.workspace, self.fence, await self._call(server, tool, arguments))

    async def discover(self, query: str) -> dict[str, Any]:
        if not isinstance(query, str) or not _terms(query):
            raise BridgeError("query_required")
        rows: list[tuple[int, str, list[Any]]] = []
        for connector in self.connectors.values():
            if connector.discovery == "catalog":
                found = await self._call(connector.name, "catalog_search", {"query": query, "max_results": MAX_ROWS})
                for short, group in (found.get("servers") or {}).items() if isinstance(found, dict) else []:
                    server = short if short == "noesis" else f"noesis-{short}"
                    for tool, scope, offline, summary in group:
                        if server in self.connectors and self.grants.allows_tool(server, tool):
                            rows.append((len(rows), server, [tool, offline, summary]))
            elif connector.discovery == "live" and self.grants.allows_server(connector.name):
                terms = _terms(query)
                for tool in await self._tools(connector.name):
                    text = f"{tool.name} {tool.description or ''}".lower()
                    score = sum(5 * (t in tool.name.lower()) + (t in text) for t in terms)
                    if score and self.grants.allows_tool(connector.name, tool.name):
                        summary = (tool.description or "").split(". ")[0][:80]
                        rows.append((-score, connector.name, [tool.name, 1, summary]))
        servers: dict[str, list[list[Any]]] = {}
        for _, server, row in sorted(rows, key=lambda r: (r[0], r[1], r[2][0]))[:MAX_ROWS]:
            servers.setdefault(server, []).append(row)
        return {"cols": ["tool", "offline", "summary"], "servers": servers}

    async def schema(self, server: str, tool: str) -> Any:
        if not self.grants.allows_tool(server, tool):
            return {"error": "not_found"}
        for connector in self.connectors.values():
            if connector.discovery == "catalog" and server.startswith("noesis"):
                return spill(self.workspace, self.fence, await self._call(
                    connector.name, "catalog_schema", {"server": server, "tool_name": tool}))
        if server in self.connectors:
            for item in await self._tools(server):
                if item.name == tool:
                    return spill(self.workspace, self.fence, {"server": server, "tool": tool,
                                                              "input_schema": item.inputSchema})
        return {"error": "not_found"}
