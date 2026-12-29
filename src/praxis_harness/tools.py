"""The fixed tools of a run. Whatever one returns is scrubbed of secrets and then held to 2 KiB."""

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from praxis_harness.bridge import Bridge, BridgeError
from praxis_harness.fence import Fence
from praxis_harness.prefix import canonical_tools
from praxis_harness.records import RecordError, attach_evidence, stage_effect
from praxis_harness.sandbox import Sandbox
from praxis_harness.scrub import SecretScrubber
from praxis_harness.skeleton import SkeletonError, language_of, skeletonize
from praxis_harness.spill import SPILL_BYTES, SpillError, read_slice, size, spill
from techne.harness.telemetry import sha256_hex

MAX_READ = 32 * 1024 * 1024
IN_THREAD = 64 * 1024  # larger results are scrubbed and spilled off the event loop, which has to stay cancellable
MAX_WRITE = 4 * 1024 * 1024

OBJ: dict[str, Any] = {"type": "object"}
STR: dict[str, Any] = {"type": "string"}


def _tool(name: str, description: str, required: list[str], properties: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "description": description, "input_schema": {
        "type": "object", "additionalProperties": False, "required": required, "properties": properties}}


LANE: dict[str, Any] = {"objective": STR, "inputs": OBJ, "capabilities": {"type": "array", "items": STR},
                        "output_schema": OBJ}

# The 9 fixed primitives, in canonical order. Frozen byte-for-byte for the whole run: never add, reorder or
# reword at runtime (prompt-cache invariance). Downstream tools are reached through discovery instead.
TOOL_SCHEMAS: list[dict[str, Any]] = canonical_tools([
    _tool("workspace_exec", "Run argv in the sandboxed staging workspace (no network unless granted).",
          ["argv"], {"argv": {"type": "array", "items": STR, "minItems": 1},
                     "timeout_s": {"type": "number", "minimum": 1, "maximum": 600}}),
    _tool("workspace_fs", "Read, write, hash or list workspace files (relative paths). skeleton returns source code "
          "with function bodies cut out.",
          ["op", "path"], {"op": {"enum": ["read", "write", "hash", "list", "skeleton"]}, "path": STR, "content": STR}),
    _tool("read_artifact_slice", "Read part of a result that was too large to show: artifact://<id>#lines=a..b or "
          "#bytes=a..b. next in the answer is the uri that continues.", ["uri"], {"uri": STR}),
    _tool("noesis_gateway", "Call an everyday Noesis tool: ask, search, claims, coverage, memory.",
          ["tool"], {"tool": STR, "arguments": OBJ}),
    _tool("discover_capabilities", "Find granted tools on connected servers by query; "
          "with server and tool, return that tool's input schema.",
          [], {"query": STR, "server": STR, "tool": STR}),
    _tool("invoke_capability", "Call a granted tool found with discover_capabilities. "
          "Results over 2 KiB come back as an artifact:// handle.",
          ["server", "tool"], {"server": STR, "tool": STR, "arguments": OBJ}),
    _tool("attach_evidence", "Record a claim with exact citation locators and an optional evidence bundle path.",
          ["statement", "locators"], {"statement": STR, "locators": {"type": "array", "items": STR},
                                      "status": {"enum": ["supported", "partial", "unverifiable"]},
                                      "bundle_path": STR}),
    _tool("stage_effect", "Propose an external write (file_write, git_commit, message_send, artifact_publish); "
          "it applies only after verification and approval.",
          ["key", "kind", "target", "payload"], {"key": STR, "kind": STR, "target": STR, "payload": OBJ}),
    _tool("delegate_subprocess", "Run a sub-task as a child process with narrower capabilities; "
          "returns its verified summary and artifact paths. Give output_schema to get validated JSON instead. "
          "lanes runs up to 10 sub-tasks in parallel, sharing budget_fraction.",
          [], {**LANE, "budget_fraction": {"type": "number", "exclusiveMinimum": 0, "maximum": 0.5},
               "lanes": {"type": "array", "minItems": 1, "maxItems": 10, "items": {
                   "type": "object", "additionalProperties": False, "required": ["objective"], "properties": LANE}}}),
])
FIELDS = {t["name"]: frozenset(t["input_schema"]["properties"]) for t in TOOL_SCHEMAS}


class ToolError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _weight(value: Any) -> int:
    """Roughly how much text a result holds."""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):
        return sum(_weight(v) + 8 for v in value.values())
    if isinstance(value, (list, tuple)):
        return sum(_weight(v) + 8 for v in value)
    return 8


@dataclass(frozen=True)
class ToolCallTelemetry:
    spill_bytes: int = 0
    artifact_sha256: str | None = None
    artifact_uri: str | None = None
    scrubber_redactions: int = 0


def _spill_info(value: Any) -> tuple[int, str | None, str | None]:
    if isinstance(value, dict) and value.get("schema") == "techne.spill-digest-v1":
        return (
            int(value.get("byte_size", 0) or 0),
            str(value["sha256"]) if isinstance(value.get("sha256"), str) else None,
            str(value["uri"]) if isinstance(value.get("uri"), str) else None,
        )
    if isinstance(value, dict) and value.get("spilled") is True:
        spill_bytes = value.get("spill_bytes")
        spill_sha = value.get("spill_sha256")
        uri = value.get("artifact_uri")
        if isinstance(spill_bytes, int) and not isinstance(spill_bytes, bool) and spill_bytes > 0:
            return (
                spill_bytes,
                str(spill_sha) if isinstance(spill_sha, str) else None,
                str(uri) if isinstance(uri, str) else None,
            )
    return 0, None, None


class WorkspaceTools:
    def __init__(self, workspace: Path, sandbox: Sandbox, fence: Fence, bridge: Bridge | None = None,
                 delegate: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None, *,
                 scrubber: SecretScrubber | None = None, saved: Callable[[int], None] | None = None,
                 allowed: frozenset[str] | None = None):
        self.allowed = allowed  # by the playbook of the run; None is every tool
        self.workspace = workspace.resolve()
        self.sandbox = sandbox
        self.fence = fence
        self.bridge = bridge
        self.delegate = delegate
        self.scrubber = scrubber or SecretScrubber()
        self.saved = saved
        self.closed = False
        self.last_telemetry: ToolCallTelemetry | None = None

    def check(self) -> None:
        """Before a spill is written: a thread may still be at it when its run was cancelled."""
        if self.closed:
            raise SpillError("run_over")
        self.fence.check()

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        """The result as the transcript gets it: scrubbed, and at most 2 KiB."""
        if self.bridge is not None and self.bridge.telemetry is not None:
            self.bridge.telemetry.last_mcp_span = None
        result = await self._dispatch(name, arguments)
        hint = str(arguments.get("path", "")) if name == "workspace_fs" else ""
        if _weight(result) > IN_THREAD:
            result, info = await asyncio.to_thread(self._contain_with_telemetry, name, result, hint)
        else:
            result, info = self._contain_with_telemetry(name, result, hint)
        self.last_telemetry = info
        if (
            self.bridge is not None
            and self.bridge.telemetry is not None
            and self.bridge.telemetry.last_mcp_span is not None
        ):
            span = self.bridge.telemetry.last_mcp_span
            span.set_attribute("aristoteles.techne.spill_bytes", info.spill_bytes)
            if info.artifact_sha256 is not None:
                span.set_attribute("aristoteles.artifact.sha256", info.artifact_sha256)
            if info.artifact_uri is not None:
                span.set_attribute("aristoteles.artifact.uri", info.artifact_uri)
            span.set_attribute("aristoteles.techne.scrubber_redactions", info.scrubber_redactions)
        return json.dumps(result, ensure_ascii=False)

    def _contain(self, name: str, result: Any, hint: str) -> Any:
        return self._contain_with_telemetry(name, result, hint)[0]

    def _contain_with_telemetry(self, name: str, result: Any, hint: str) -> tuple[Any, ToolCallTelemetry]:
        result, redactions = self.scrubber.scrub_with_count(result)
        if name == "delegate_subprocess" and isinstance(result, dict) and "lanes" in result:
            return result, ToolCallTelemetry(
                spill_bytes=0, artifact_sha256=sha256_hex(result), scrubber_redactions=redactions
            )
        if size(result) <= SPILL_BYTES:
            s_bytes, s_sha, s_uri = _spill_info(result)
            return result, ToolCallTelemetry(
                spill_bytes=s_bytes,
                artifact_sha256=s_sha or sha256_hex(result),
                artifact_uri=s_uri,
                scrubber_redactions=redactions,
            )
        if name in ("workspace_exec", "workspace_fs") and isinstance(result, dict):
            # Text is stored as text, so that its lines are the lines of the slices.
            keys = [k for k in ("stdout", "stderr", "content") if isinstance(result.get(k), str)]
            room = SPILL_BYTES - size({**result, **{k: "" for k in keys}})
            share = room // max(len(keys), 1)
            total_spill = 0
            first_sha: str | None = None
            first_uri: str | None = None
            for key in keys:  # a stream that needs less than its share leaves the rest to the other
                others = sum(min(size(result[k]), share) for k in keys if k != key)
                spilled = spill(self.workspace, self, result[key], hint=hint, saved=self.saved, limit=room - others)
                s_bytes, s_sha, s_uri = _spill_info(spilled)
                total_spill += s_bytes
                if first_sha is None and s_sha is not None:
                    first_sha, first_uri = s_sha, s_uri
                result = {**result, key: spilled}
            return result, ToolCallTelemetry(
                spill_bytes=total_spill,
                artifact_sha256=first_sha or sha256_hex(result),
                artifact_uri=first_uri,
                scrubber_redactions=redactions,
            )
        spilled = spill(self.workspace, self, result, saved=self.saved)
        s_bytes, s_sha, s_uri = _spill_info(spilled)
        return spilled, ToolCallTelemetry(
            spill_bytes=s_bytes,
            artifact_sha256=s_sha or sha256_hex(spilled),
            artifact_uri=s_uri,
            scrubber_redactions=redactions,
        )

    async def _dispatch(self, name: str, arguments: dict[str, Any]) -> Any:
        # Left out in silence, a misspelled field looks to the model like a tool that does not listen.
        if name in FIELDS and (unknown := sorted(set(arguments) - FIELDS[name])):
            raise ToolError(f"unknown_arguments: {', '.join(unknown)[:100]}; known are {', '.join(sorted(FIELDS[name]))}")
        self.fence.check()
        if self.allowed is not None and name not in self.allowed:
            raise ToolError("tool_not_in_playbook")
        try:
            if name == "workspace_exec":
                return await self._exec(arguments)
            if name == "workspace_fs":
                return self._fs(arguments)
            if name == "read_artifact_slice":
                return read_slice(self.workspace, arguments.get("uri"))
            if name == "attach_evidence":
                return attach_evidence(self.workspace, self.fence, arguments.get("statement"),
                                       arguments.get("locators"), arguments.get("status", "supported"),
                                       arguments.get("bundle_path"))
            if name == "stage_effect":
                return stage_effect(self.workspace, self.fence, arguments.get("key"),
                                    arguments.get("kind"), arguments.get("target"), arguments.get("payload"))
            if name == "delegate_subprocess":
                if self.delegate is None:
                    raise ToolError("delegation_unavailable")
                return await self.delegate(arguments)
            if name in ("noesis_gateway", "discover_capabilities", "invoke_capability"):
                return await self._bridge(name, arguments)
        except (BridgeError, RecordError, SpillError, SkeletonError) as exc:
            raise ToolError(exc.code) from None
        raise ToolError("unknown_tool")

    async def _bridge(self, name: str, arguments: dict[str, Any]) -> Any:
        if self.bridge is None:
            raise ToolError("no_connected_servers")
        if name == "noesis_gateway":
            return await self.bridge.invoke("noesis", arguments.get("tool"), arguments.get("arguments", {}))
        if name == "invoke_capability":
            return await self.bridge.invoke(arguments.get("server"), arguments.get("tool"),
                                            arguments.get("arguments", {}))
        if arguments.get("server") is not None or arguments.get("tool") is not None:
            return await self.bridge.schema(str(arguments.get("server")), str(arguments.get("tool")))
        return await self.bridge.discover(arguments.get("query", ""))

    async def _exec(self, arguments: dict[str, Any]) -> dict[str, Any]:
        argv = arguments.get("argv")
        timeout = arguments.get("timeout_s", 60)
        if not isinstance(argv, list) or not argv or any(not isinstance(a, str) for a in argv):
            raise ToolError("invalid_argv")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 600:
            raise ToolError("invalid_timeout")
        result = await self.sandbox.run(argv, timeout=float(timeout))
        return {"exit_code": result.exit_code, "stdout": result.stdout, "stderr": result.stderr,
                "timed_out": result.timed_out, "truncated": result.truncated}

    def _resolve(self, raw: Any) -> Path:
        if not isinstance(raw, str) or not raw or "\x00" in raw or Path(raw).is_absolute():
            raise ToolError("invalid_path")
        target = (self.workspace / raw).resolve()
        if target != self.workspace and self.workspace not in target.parents:
            raise ToolError("path_outside_workspace")
        return target

    def _fs(self, arguments: dict[str, Any]) -> Any:
        op = arguments.get("op")
        target = self._resolve(arguments.get("path"))
        if op == "read":
            if not target.is_file():
                raise ToolError("not_a_file")
            data = target.read_bytes()
            return {"content": data[:MAX_READ].decode(errors="replace"), "bytes": len(data),
                    "truncated": len(data) > MAX_READ}
        if op == "skeleton":
            if not target.is_file():
                raise ToolError("not_a_file")
            source = target.read_bytes()[:MAX_WRITE].decode(errors="replace")
            return {"content": skeletonize(source, language_of(str(target)) or ""), "source_bytes": len(source.encode())}
        if op == "hash":
            if not target.is_file():
                raise ToolError("not_a_file")
            return {"sha256": hashlib.sha256(target.read_bytes()).hexdigest()}
        if op == "list":
            if not target.is_dir():
                raise ToolError("not_a_directory")
            return sorted(p.name + ("/" if p.is_dir() else "") for p in target.iterdir())
        if op == "write":
            content = arguments.get("content")
            if not isinstance(content, str) or len(content.encode()) > MAX_WRITE:
                raise ToolError("invalid_content")
            self.fence.check()  # never write after this worker generation was superseded
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
            return {"written": len(content.encode())}
        raise ToolError("invalid_op")
