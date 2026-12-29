"""Authority-filtered MCP meta-bridge: discovery, invocation and a workspace spill for large results.

Downstream servers (Noesis, Modulo, Laplace, audit-core, ...) are configured connectors. The model
never sees their schemas up front: it discovers compact rows, asks for one schema on demand, and
invokes by name. Every invocation is checked against the kernel's grant view, and against the tools of the
run's phase, before a connection opens (TECHNE-203). What a tool returns is scrubbed and, over 2 KiB, spilled
by ``WorkspaceTools``.
"""

import asyncio
import contextlib
import json
import math
import re
import ssl
import time
from collections.abc import Awaitable
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client
from mcp.shared._httpx_utils import McpHttpClientFactory
from pydantic import AnyUrl

from praxis_harness.authority import GrantView
from praxis_harness.fence import Fence
from praxis_harness.tls import ClientTLS
from praxis_harness.tracing import TracedClient
from techne.harness.telemetry import (
    VALID_BASANOS_LEDGER_STATUSES,
    VALID_CHORA_LANES,
    VALID_CHORA_STATUSES,
    VALID_LAPLACE_LANES,
    VALID_LAPLACE_OUTCOMES,
    VALID_LOGOS_LANES,
    VALID_LOGOS_PLANES,
    VALID_LOGOS_VERDICTS,
    VALID_MEV_ARCHETYPES,
    VALID_MEV_GATE_STATUSES,
    VALID_MEV_STAGES,
    VALID_MORPHE_CUSTODY_MODES,
    VALID_MORPHE_STAGES,
    VALID_OIKOS_SLICES,
    TelemetryRecorder,
    W3CTraceContext,
    classify_mcp_outcome,
    current_trace_context,
    sha256_hex,
)

MAX_ROWS = 8
CONNECT_S = 20.0
WORKSPACE = "{workspace}"  # in a stdio command: the directory of the run
_BASANOS_PHASE_RE = re.compile(r"^p(?:[0-9]|10)$")
_BASANOS_TOOL_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,63}$")
_MEV_PHASES: frozenset[str] = frozenset({"target_select", "econ_assay", "alpha_compile", "mev_sim"})
T = TypeVar("T")


def _basanos_attributes(
    server: str,
    tool: str,
    *,
    phase: str | None = None,
    payload: Any = None,
    default_status: str = "ran",
) -> dict[str, Any]:
    """Emit ADR-0015 §4.2 zero-content telemetry tags for ``basanos-mcp`` calls."""
    if server != "basanos-mcp":
        return {}
    attrs: dict[str, Any] = {}
    if isinstance(phase, str) and _BASANOS_PHASE_RE.fullmatch(phase):
        attrs["aristoteles.basanos.phase"] = phase
    if _BASANOS_TOOL_RE.fullmatch(tool):
        attrs["aristoteles.basanos.tool"] = tool
    status = default_status
    if isinstance(payload, dict):
        raw_status = payload.get("ledger_status")
        if isinstance(raw_status, str) and raw_status in VALID_BASANOS_LEDGER_STATUSES:
            status = raw_status
    if status in VALID_BASANOS_LEDGER_STATUSES:
        attrs["aristoteles.basanos.ledger_status"] = status
    return attrs


def _mev_attributes(
    *,
    phase: str | None = None,
    payload: Any = None,
    default_status: str = "pass",
) -> dict[str, Any]:
    """Emit Domain I v3.0 zero-content ``aristoteles.mev.*`` tags (timings, counts, status codes only)."""
    raw_stage = payload.get("mev_stage") if isinstance(payload, dict) else None
    stage = raw_stage if isinstance(raw_stage, str) and raw_stage in VALID_MEV_STAGES else None
    if stage is None:
        if isinstance(phase, str) and phase in _MEV_PHASES:
            stage = phase
        else:
            return {}
    attrs: dict[str, Any] = {"aristoteles.mev.stage": stage}
    status = default_status
    if isinstance(payload, dict):
        raw_status = payload.get("gate_status")
        if isinstance(raw_status, str) and raw_status in VALID_MEV_GATE_STATUSES:
            status = raw_status
        for count_key in ("candidates_in", "candidates_out"):
            val = payload.get(count_key)
            if not isinstance(val, bool) and isinstance(val, int) and val >= 0:
                attrs[f"aristoteles.mev.{count_key}"] = val
        arch = payload.get("archetype")
        if isinstance(arch, str) and arch in VALID_MEV_ARCHETYPES:
            attrs["aristoteles.mev.archetype"] = arch
    if status in VALID_MEV_GATE_STATUSES:
        attrs["aristoteles.mev.gate_status"] = status
    return attrs


def _morphe_attributes(
    server: str,
    *,
    phase: str | None = None,
    payload: Any = None,
) -> dict[str, Any]:
    """Emit Domain IV (ADR-0018) zero-content ``aristoteles.morphe.*`` tags (never proprietary RTL or NDA PDK names)."""
    raw_stage = payload.get("morphe_stage") if isinstance(payload, dict) else None
    stage = raw_stage if isinstance(raw_stage, str) and raw_stage in VALID_MORPHE_STAGES else None
    if stage is None and isinstance(phase, str) and phase in VALID_MORPHE_STAGES:
        stage = phase
    if stage is None and server != "morphe":
        return {}
    attrs: dict[str, Any] = {}
    if stage is not None:
        attrs["aristoteles.morphe.stage"] = stage
    if isinstance(payload, dict):
        slack = payload.get("slack_ns")
        if not isinstance(slack, bool) and isinstance(slack, (int, float)) and math.isfinite(float(slack)):
            attrs["aristoteles.morphe.slack_ns"] = float(slack)
        for int_key in ("cell_count", "drc_count", "lvs_count", "solver_runtime_ms"):
            val = payload.get(int_key)
            if not isinstance(val, bool) and isinstance(val, int) and val >= 0:
                attrs[f"aristoteles.morphe.{int_key}"] = val
        custody_mode = payload.get("custody_mode")
        if isinstance(custody_mode, str) and custody_mode in VALID_MORPHE_CUSTODY_MODES:
            attrs["aristoteles.morphe.custody_mode"] = custody_mode
    return attrs


def _oikos_attributes(
    server: str,
    *,
    payload: Any = None,
) -> dict[str, Any]:
    """Emit Domain V/VI (ADR-0019) zero-content ``aristoteles.oikos.*`` tags (never raw paths or journal text)."""
    if not isinstance(payload, dict):
        return {}
    if server not in ("oikos", "modulo", "basanos-mcp") and not any(
        k in payload
        for k in (
            "heavy_solver_flock_wait_ms",
            "slice_name",
            "memory_usage_mib",
            "psi_some_avg10",
            "otlp_schema_violation_count",
        )
    ):
        return {}
    attrs: dict[str, Any] = {}
    for int_key in ("heavy_solver_flock_wait_ms", "otlp_schema_violation_count"):
        val = payload.get(int_key)
        if not isinstance(val, bool) and isinstance(val, int) and val >= 0:
            attrs[f"aristoteles.oikos.{int_key}"] = val
    slice_name = payload.get("slice_name")
    if isinstance(slice_name, str) and slice_name in VALID_OIKOS_SLICES:
        attrs["aristoteles.oikos.slice_name"] = slice_name
    mem = payload.get("memory_usage_mib")
    if not isinstance(mem, bool) and isinstance(mem, (int, float)) and math.isfinite(float(mem)) and float(mem) >= 0:
        attrs["aristoteles.oikos.memory_usage_mib"] = float(mem)
    psi = payload.get("psi_some_avg10")
    if (
        not isinstance(psi, bool)
        and isinstance(psi, (int, float))
        and math.isfinite(float(psi))
        and 0.0 <= float(psi) <= 100.0
    ):
        attrs["aristoteles.oikos.psi_some_avg10"] = float(psi)
    return attrs


def _chora_attributes(
    server: str,
    *,
    payload: Any = None,
) -> dict[str, Any]:
    """Emit ADR-0017 zero-content ``aristoteles.chora.*`` and ``aristoteles.oikos.flock_wait_ms`` tags."""
    if not isinstance(payload, dict) or server in ("logos", "laplace"):
        return {}
    if server != "chora" and not any(
        k in payload for k in ("chora_lane", "flock_wait_ms", "trajectories_executed")
    ):
        return {}
    attrs: dict[str, Any] = {}
    lane = payload.get("chora_lane") or payload.get("lane")
    if isinstance(lane, str) and lane in VALID_CHORA_LANES:
        attrs["aristoteles.chora.lane"] = lane
    status = payload.get("status")
    if isinstance(status, str) and status in VALID_CHORA_STATUSES:
        attrs["aristoteles.chora.status"] = status
    traj = payload.get("trajectories_executed")
    if not isinstance(traj, bool) and isinstance(traj, int) and traj >= 0:
        attrs["aristoteles.chora.trajectories"] = traj
    flock_wait = payload.get("flock_wait_ms")
    if not isinstance(flock_wait, bool) and isinstance(flock_wait, int) and flock_wait >= 0:
        attrs["aristoteles.oikos.flock_wait_ms"] = flock_wait
    for src_key, attr_key in (
        ("model_sha256", "aristoteles.chora.model_sha256"),
        ("output_sha256", "aristoteles.chora.output_sha256"),
    ):
        digest = payload.get(src_key)
        if isinstance(digest, str) and len(digest) == 64 and all(c in "0123456789abcdef" for c in digest):
            attrs[attr_key] = digest
    return attrs


def _logos_attributes(
    server: str,
    *,
    payload: Any = None,
) -> dict[str, Any]:
    """Emit ADR-0021 zero-content ``aristoteles.logos.*`` and ``heavy_solver_flock_wait_ms`` tags."""
    if not isinstance(payload, dict) or server == "laplace":
        return {}
    if server != "logos" and not any(
        k in payload for k in ("logos_lane", "logos_plane", "logos_verdict", "heavy_flock_wait_ms")
    ):
        return {}
    attrs: dict[str, Any] = {}
    lane = payload.get("logos_lane") or payload.get("lane")
    if isinstance(lane, str) and lane in VALID_LOGOS_LANES:
        attrs["aristoteles.logos.lane"] = lane
    plane = payload.get("logos_plane") or payload.get("plane")
    if isinstance(plane, str) and plane in VALID_LOGOS_PLANES:
        attrs["aristoteles.logos.plane"] = plane
    verdict = payload.get("logos_verdict") or payload.get("verdict") or payload.get("status")
    if isinstance(verdict, str) and verdict in VALID_LOGOS_VERDICTS:
        attrs["aristoteles.logos.verdict"] = verdict
    flock_wait = payload.get("heavy_solver_flock_wait_ms")
    if flock_wait is None:
        flock_wait = payload.get("heavy_flock_wait_ms")
    if not isinstance(flock_wait, bool) and isinstance(flock_wait, int) and flock_wait >= 0:
        attrs["aristoteles.oikos.heavy_solver_flock_wait_ms"] = flock_wait
    for src_key, attr_key in (
        ("input_sha256", "aristoteles.logos.input_sha256"),
        ("output_sha256", "aristoteles.logos.output_sha256"),
    ):
        digest = payload.get(src_key)
        if isinstance(digest, str) and len(digest) == 64 and all(c in "0123456789abcdef" for c in digest):
            attrs[attr_key] = digest
    return attrs


def _normalize_hex64(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value[7:] if value.startswith("sha256:") else value
    if len(raw) == 64 and all(c in "0123456789abcdef" for c in raw):
        return raw
    return None


def _laplace_attributes(
    server: str,
    *,
    payload: Any = None,
) -> dict[str, Any]:
    """Emit ADR-0022 zero-content ``aristoteles.laplace.*`` tags (never raw guest memory/stack/code)."""
    if not isinstance(payload, dict) or server in ("logos", "chora"):
        return {}
    if server != "laplace" and not any(
        k in payload for k in ("laplace_lane", "laplace_outcome", "epochs_diverged", "schedule_sha256", "canary_double_run")
    ):
        return {}
    attrs: dict[str, Any] = {}
    lane = payload.get("laplace_lane") or payload.get("lane")
    if isinstance(lane, str) and lane in VALID_LAPLACE_LANES:
        attrs["aristoteles.laplace.lane"] = lane
    slice_name = payload.get("slice_name")
    if isinstance(slice_name, str) and slice_name in VALID_OIKOS_SLICES:
        attrs["aristoteles.laplace.slice_name"] = slice_name
        attrs["aristoteles.oikos.slice_name"] = slice_name
    outcome = payload.get("laplace_outcome") or payload.get("outcome") or payload.get("status")
    if isinstance(outcome, str) and outcome in VALID_LAPLACE_OUTCOMES:
        attrs["aristoteles.laplace.outcome"] = outcome
    epochs = payload.get("epochs_diverged")
    if epochs is None and isinstance(payload.get("canary_double_run"), dict):
        epochs = payload["canary_double_run"].get("epochs_diverged")
    if not isinstance(epochs, bool) and isinstance(epochs, int) and epochs >= 0:
        attrs["aristoteles.laplace.epochs_diverged"] = epochs
    flock_wait = payload.get("heavy_flock_wait_ms")
    if flock_wait is None:
        flock_wait = payload.get("heavy_solver_flock_wait_ms")
    if not isinstance(flock_wait, bool) and isinstance(flock_wait, int) and flock_wait >= 0:
        attrs["aristoteles.laplace.heavy_flock_wait_ms"] = flock_wait
        attrs["aristoteles.oikos.heavy_solver_flock_wait_ms"] = flock_wait
    for src_key, attr_key in (
        ("target_sha256", "aristoteles.laplace.target_sha256"),
        ("schedule_sha256", "aristoteles.laplace.schedule_sha256"),
    ):
        digest = _normalize_hex64(payload.get(src_key))
        if digest is not None:
            attrs[attr_key] = digest
    return attrs


def _call_extra_attributes(
    server: str,
    tool: str,
    *,
    phase: str | None = None,
    payload: Any = None,
    basanos_default: str = "ran",
    mev_default: str = "pass",
) -> dict[str, Any] | None:
    attrs = _basanos_attributes(server, tool, phase=phase, payload=payload, default_status=basanos_default)
    attrs.update(_mev_attributes(phase=phase, payload=payload, default_status=mev_default))
    attrs.update(_morphe_attributes(server, phase=phase, payload=payload))
    attrs.update(_oikos_attributes(server, payload=payload))
    attrs.update(_chora_attributes(server, payload=payload))
    attrs.update(_logos_attributes(server, payload=payload))
    attrs.update(_laplace_attributes(server, payload=payload))
    return attrs or None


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
        if WORKSPACE in self.command[:1]:
            raise ValueError(f"connector {self.name}: the workspace is an argument, not the program")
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


@dataclass
class _Session:
    """One server connection. A task of its own opens and closes it, because the SDK's transports must be left in
    the task that entered them; that is what lets several connections open at the same time."""

    client: "asyncio.Future[ClientSession]"
    closing: asyncio.Event = field(default_factory=asyncio.Event)
    owner: "asyncio.Task[None] | None" = None


def _whole_answer(payload: Any) -> AnyUrl | None:
    """Metron gives a large answer as a digest and a resource with the whole of it. The digest is for models that
    talk to it themselves; here the whole answer is read, and spilled to the workspace like any other."""
    spilled = payload.get("spilled") if isinstance(payload, dict) else None
    uri = spilled.get("uri") if isinstance(spilled, dict) else None
    return AnyUrl(uri) if isinstance(uri, str) and uri.startswith("metron://answers/") else None


class Bridge:
    """Per-attempt MCP sessions, opened on first use. ``phase`` is the set of tools the run may use now, as
    ``<server>`` or ``<server>/<tool>`` entries; ``None`` is every granted tool."""

    def __init__(self, connectors: dict[str, Connector], grants: GrantView, fence: Fence,
                 phase: frozenset[str] | None = None, workspace: Path | None = None, *,
                 telemetry: TelemetryRecorder | None = None):
        self.connectors = connectors
        self.workspace = workspace
        self.grants = grants
        self.fence = fence
        self.phase = phase
        self.telemetry = telemetry
        self.sessions: dict[str, _Session] = {}
        self.tool_lists: dict[str, list[Any]] = {}

    async def aclose(self) -> None:
        owners = [s.owner for s in self.sessions.values() if s.owner is not None]
        for session in self.sessions.values():
            session.closing.set()
        self.sessions.clear()
        try:
            await asyncio.gather(*owners, return_exceptions=True)
        except asyncio.CancelledError:
            for owner in owners:
                owner.cancel()
            raise

    def abort(self) -> None:
        """Hard cancel: drop every connection now, without a goodbye."""
        for session in self.sessions.values():
            if session.owner is not None:
                session.owner.cancel()

    def in_phase(self, server: str, tool: str) -> bool:
        return self.phase is None or server in self.phase or f"{server}/{tool}" in self.phase

    def visible(self, server: str, tool: str) -> bool:
        return self.grants.allows_tool(server, tool) and self.in_phase(server, tool)

    async def _own(self, connector: Connector, session: _Session) -> None:
        try:
            async with AsyncExitStack() as stack:
                if connector.transport == "http":
                    assert connector.url is not None
                    headers = {"Authorization": f"Bearer {connector.bearer}"} if connector.bearer else None
                    read, write, _ = await stack.enter_async_context(streamablehttp_client(
                        connector.url, headers=headers, httpx_client_factory=http_client_factory(connector)))
                else:
                    if WORKSPACE in connector.command and self.workspace is None:
                        raise BridgeError("server_unavailable")
                    args = [str(self.workspace) if arg == WORKSPACE else arg for arg in connector.command[1:]]
                    params = StdioServerParameters(command=connector.command[0], args=args)
                    read, write = await stack.enter_async_context(stdio_client(params))
                client = await stack.enter_async_context(ClientSession(read, write))
                await client.initialize()
                session.client.set_result(client)
                await session.closing.wait()
        except BaseException as exc:
            if not session.client.done():
                session.client.set_exception(BridgeError("server_unavailable"))
                session.client.exception()  # retrieved: nobody may be waiting any more
            if isinstance(exc, asyncio.CancelledError):
                raise

    async def _session(self, name: str) -> _Session:
        connector = self.connectors.get(name)
        if connector is None:
            raise BridgeError("unknown_server")
        session = self.sessions.get(name)
        if session is None or session.owner is None or session.owner.done():
            session = _Session(asyncio.get_running_loop().create_future())
            session.owner = asyncio.create_task(self._own(connector, session))
            self.sessions[name] = session
        try:
            await asyncio.wait_for(asyncio.shield(session.client), CONNECT_S)
        except TimeoutError:
            assert session.owner is not None
            session.owner.cancel()
            raise BridgeError("server_unavailable") from None
        return session

    @staticmethod
    async def _while_connected(session: _Session, call: Awaitable[T]) -> T:
        """Await ``call``, but not beyond the life of its connection."""
        assert session.owner is not None
        task = asyncio.ensure_future(call)
        try:
            await asyncio.wait({task, session.owner}, return_when=asyncio.FIRST_COMPLETED)
            if not task.done():
                raise BridgeError("server_connection_lost")
            return task.result()
        except (BridgeError, asyncio.CancelledError):
            raise
        except Exception:
            raise BridgeError("server_request_failed") from None
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    async def _call(self, server: str, tool: str, arguments: dict[str, Any]) -> Any:
        start_ns = time.time_ns()
        args_sha = sha256_hex(arguments)
        parent_ctx = current_trace_context()
        if self.telemetry is not None:
            base_ctx = parent_ctx or self.telemetry.root_context
            call_ctx: W3CTraceContext | None = base_ctx.child()
        elif parent_ctx is not None:
            call_ctx = parent_ctx.child()
        else:
            call_ctx = None
        meta = call_ctx.to_mcp_meta() if call_ctx is not None else None
        try:
            session = await self._session(server)
            result = await self._while_connected(
                session, session.client.result().call_tool(tool, arguments, meta=meta)
            )
        except Exception:
            if self.telemetry is not None:
                self.telemetry.record_mcp_call(
                    tool_name=f"{server}/{tool}",
                    outcome="protocol_error",
                    arguments_sha256=args_sha,
                    parent=parent_ctx,
                    context=call_ctx,
                    extra_attributes=_call_extra_attributes(
                        server, tool, phase=self.telemetry.phase, basanos_default="error", mev_default="error"
                    ),
                    start_time_unix_nano=start_ns,
                )
            raise
        if result.structuredContent is not None:
            payload: Any = result.structuredContent
        else:
            text = "".join(getattr(part, "text", "") for part in result.content)
            try:
                payload = json.loads(text)
            except ValueError:
                payload = text
        if result.isError:
            if self.telemetry is not None:
                self.telemetry.record_mcp_call(
                    tool_name=f"{server}/{tool}",
                    outcome="tool_error",
                    arguments_sha256=args_sha,
                    artifact_sha256=sha256_hex(payload),
                    parent=parent_ctx,
                    context=call_ctx,
                    extra_attributes=_call_extra_attributes(
                        server, tool, phase=self.telemetry.phase, payload=payload, basanos_default="error", mev_default="error"
                    ),
                    start_time_unix_nano=start_ns,
                )
            return {"error": payload}
        if uri := _whole_answer(payload):
            try:
                read = await self._while_connected(session, session.client.result().read_resource(uri))
                payload = json.loads("".join(getattr(part, "text", "") for part in read.contents))
            except Exception:
                if self.telemetry is not None:
                    self.telemetry.record_mcp_call(
                        tool_name=f"{server}/{tool}",
                        outcome="protocol_error",
                        arguments_sha256=args_sha,
                        parent=parent_ctx,
                        context=call_ctx,
                        extra_attributes=_basanos_attributes(
                            server, tool, phase=self.telemetry.phase, default_status="error"
                        ),
                        start_time_unix_nano=start_ns,
                    )
                raise BridgeError("server_request_failed") from None
        if self.telemetry is not None:
            outcome = classify_mcp_outcome(payload, is_error=False)
            self.telemetry.record_mcp_call(
                tool_name=f"{server}/{tool}",
                outcome=outcome,
                arguments_sha256=args_sha,
                artifact_sha256=sha256_hex(payload),
                parent=parent_ctx,
                context=call_ctx,
                extra_attributes=_call_extra_attributes(
                    server, tool, phase=self.telemetry.phase, payload=payload, basanos_default="ran", mev_default="pass"
                ),
                start_time_unix_nano=start_ns,
            )
        return payload

    async def _tools(self, server: str) -> list[Any]:
        if server not in self.tool_lists:
            session = await self._session(server)
            listed = await self._while_connected(session, session.client.result().list_tools())
            self.tool_lists[server] = list(listed.tools)
        return self.tool_lists[server]

    async def list_tools(self, server: str) -> list[Any]:
        """A server's catalog as this run may see it: granted, and part of its phase."""
        if not self.grants.allows_server(server):
            return []
        return [tool for tool in await self._tools(server) if self.visible(server, tool.name)]

    async def invoke(self, server: Any, tool: Any, arguments: Any) -> Any:
        if not isinstance(server, str) or not isinstance(tool, str) or not isinstance(arguments, dict):
            raise BridgeError("invalid_invocation: server and tool are names, and arguments is an object")
        if not self.grants.allows_tool(server, tool):
            if self.telemetry is not None:
                self.telemetry.record_mcp_call(
                    tool_name=f"{server}/{tool}",
                    outcome="protocol_error",
                    arguments_sha256=sha256_hex(arguments),
                    extra_attributes=_call_extra_attributes(
                        server, tool, phase=self.telemetry.phase, basanos_default="blocked", mev_default="blocked"
                    ),
                )
            raise BridgeError("capability_not_granted")  # rejected before any connection opens
        if not self.in_phase(server, tool):
            if self.telemetry is not None:
                self.telemetry.record_mcp_call(
                    tool_name=f"{server}/{tool}",
                    outcome="protocol_error",
                    arguments_sha256=sha256_hex(arguments),
                    extra_attributes=_call_extra_attributes(
                        server, tool, phase=self.telemetry.phase, basanos_default="blocked", mev_default="blocked"
                    ),
                )
            raise BridgeError("capability_not_in_phase")
        if server not in self.connectors:
            if self.telemetry is not None:
                self.telemetry.record_mcp_call(
                    tool_name=f"{server}/{tool}",
                    outcome="protocol_error",
                    arguments_sha256=sha256_hex(arguments),
                    extra_attributes=_call_extra_attributes(
                        server, tool, phase=self.telemetry.phase, basanos_default="error", mev_default="error"
                    ),
                )
            raise BridgeError("unknown_server")
        self.fence.check()
        result = await self._call(server, tool, arguments)
        if isinstance(result, dict) and "error" in result and (ignored := self._unknown(server, tool, arguments)):
            return {**result, "unknown_arguments": ignored}
        return result

    def _unknown(self, server: str, tool: str, arguments: dict[str, Any]) -> dict[str, list[str]] | None:
        """Many servers ignore a field they do not know. When a call failed, the model has to learn that it wrote one."""
        for item in self.tool_lists.get(server, []):
            if item.name == tool and (extra := sorted(set(arguments) - set(item.inputSchema.get("properties", {})))):
                return {"given": extra, "known": sorted(item.inputSchema.get("properties", {}))}
        return None

    async def _rows(self, connector: Connector, query: str) -> list[tuple[int, str, list[Any]]]:
        rows: list[tuple[int, str, list[Any]]] = []
        if connector.discovery == "catalog":
            found = await self._call(connector.name, "catalog_search", {"query": query, "max_results": MAX_ROWS})
            for short, group in (found.get("servers") or {}).items() if isinstance(found, dict) else []:
                server = short if short == "noesis" else f"noesis-{short}"
                for tool, scope, offline, summary in group:
                    if server in self.connectors and self.visible(server, tool):
                        rows.append((len(rows), server, [tool, offline, summary]))
            return rows
        terms = _terms(query)
        for tool in await self.list_tools(connector.name):
            text = f"{connector.name} {tool.name} {tool.description or ''}".lower()
            score = sum(5 * (t in tool.name.lower()) + (t in text) for t in terms)
            if score or not terms:
                rows.append((-score, connector.name, [tool.name, 1, (tool.description or "").split(". ")[0][:80]]))
        return rows

    async def discover(self, query: str) -> dict[str, Any]:
        """Search every connected server at once. One that does not answer is named, and hides nothing else."""
        if not isinstance(query, str):
            raise BridgeError("query_required")
        asked = [c for c in self.connectors.values() if c.discovery == "catalog"
                 or (c.discovery == "live" and self.grants.allows_server(c.name))]
        if not _terms(query):  # what is there: the servers of this run, but not a whole catalogue
            asked = [c for c in asked if c.discovery == "live"]
            if not asked:
                raise BridgeError("query_required")
        answers = await asyncio.gather(*(self._rows(c, query) for c in asked), return_exceptions=True)
        rows: list[tuple[int, str, list[Any]]] = []
        unavailable = []
        for connector, answer in zip(asked, answers):
            if isinstance(answer, BridgeError):
                unavailable.append(connector.name)
            elif isinstance(answer, BaseException):
                raise answer
            else:
                rows += answer
        servers: dict[str, list[list[Any]]] = {}
        for _, server, row in sorted(rows, key=lambda r: (r[0], r[1], r[2][0]))[:MAX_ROWS]:
            servers.setdefault(server, []).append(row)
        result: dict[str, Any] = {"cols": ["tool", "offline", "summary"], "servers": servers}
        if unavailable:
            result["unavailable"] = sorted(unavailable)
        return result

    async def schema(self, server: str, tool: str) -> Any:
        if not self.visible(server, tool):
            return {"error": "not_found"}
        for connector in self.connectors.values():
            if connector.discovery == "catalog" and server.startswith("noesis"):
                return await self._call(connector.name, "catalog_schema", {"server": server, "tool_name": tool})
        if server in self.connectors:
            for item in await self._tools(server):
                if item.name == tool:
                    said = (item.description or "").strip()[:4000]
                    return {"server": server, "tool": tool, **({"description": said} if said else {}), "input_schema": item.inputSchema}
        return {"error": "not_found"}
