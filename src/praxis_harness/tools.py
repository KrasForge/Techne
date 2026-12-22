"""Workspace primitives: ``workspace_exec`` (Bubblewrap) and ``workspace_fs`` (confined file ops)."""

import hashlib
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from praxis_harness.bridge import Bridge, BridgeError
from praxis_harness.fence import Fence
from praxis_harness.prefix import canonical_tools
from praxis_harness.records import RecordError, attach_evidence, stage_effect
from praxis_harness.sandbox import Sandbox

MAX_READ = 256 * 1024
MAX_WRITE = 4 * 1024 * 1024

OBJ: dict[str, Any] = {"type": "object"}
STR: dict[str, Any] = {"type": "string"}


def _tool(name: str, description: str, required: list[str], properties: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "description": description, "input_schema": {
        "type": "object", "additionalProperties": False, "required": required, "properties": properties}}


# The 8 fixed primitives, in canonical order. Frozen byte-for-byte for the whole run: never add, reorder or
# reword at runtime (prompt-cache invariance). Downstream tools are reached through discovery instead.
TOOL_SCHEMAS: list[dict[str, Any]] = canonical_tools([
    _tool("workspace_exec", "Run argv in the sandboxed staging workspace (no network unless granted).",
          ["argv"], {"argv": {"type": "array", "items": STR, "minItems": 1},
                     "timeout_s": {"type": "number", "minimum": 1, "maximum": 600}}),
    _tool("workspace_fs", "Read, write, hash or list workspace files (relative paths).",
          ["op", "path"], {"op": {"enum": ["read", "write", "hash", "list"]}, "path": STR, "content": STR}),
    _tool("noesis_gateway", "Call an everyday Noesis tool: ask, search, claims, coverage, memory.",
          ["tool"], {"tool": STR, "arguments": OBJ}),
    _tool("discover_capabilities", "Find granted tools on connected servers by query; "
          "with server and tool, return that tool's input schema.",
          [], {"query": STR, "server": STR, "tool": STR}),
    _tool("invoke_capability", "Call a granted tool found with discover_capabilities. "
          "Results over 2 KiB come back as a workspace file handle.",
          ["server", "tool"], {"server": STR, "tool": STR, "arguments": OBJ}),
    _tool("attach_evidence", "Record a claim with exact citation locators and an optional evidence bundle path.",
          ["statement", "locators"], {"statement": STR, "locators": {"type": "array", "items": STR},
                                      "status": {"enum": ["supported", "partial", "unverifiable"]},
                                      "bundle_path": STR}),
    _tool("stage_effect", "Propose an external write (file_write, git_commit, message_send, artifact_publish); "
          "it applies only after verification and approval.",
          ["key", "kind", "target", "payload"], {"key": STR, "kind": STR, "target": STR, "payload": OBJ}),
    _tool("delegate_subprocess", "Run a sub-task as a child process with narrower capabilities; "
          "returns its verified summary and artifact paths.",
          ["objective"], {"objective": STR, "inputs": OBJ, "capabilities": {"type": "array", "items": STR},
                          "budget_fraction": {"type": "number", "exclusiveMinimum": 0, "maximum": 0.5}}),
])


class ToolError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class WorkspaceTools:
    def __init__(self, workspace: Path, sandbox: Sandbox, fence: Fence, bridge: Bridge | None = None,
                 delegate: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None):
        self.workspace = workspace.resolve()
        self.sandbox = sandbox
        self.fence = fence
        self.bridge = bridge
        self.delegate = delegate

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        self.fence.check()
        try:
            if name == "workspace_exec":
                return await self._exec(arguments)
            if name == "workspace_fs":
                return self._fs(arguments)
            if name == "attach_evidence":
                return json.dumps(attach_evidence(self.workspace, self.fence, arguments.get("statement"),
                                                  arguments.get("locators"), arguments.get("status", "supported"),
                                                  arguments.get("bundle_path")))
            if name == "stage_effect":
                return json.dumps(stage_effect(self.workspace, self.fence, arguments.get("key"),
                                               arguments.get("kind"), arguments.get("target"), arguments.get("payload")))
            if name == "delegate_subprocess":
                if self.delegate is None:
                    raise ToolError("delegation_unavailable")
                return json.dumps(await self.delegate(arguments), ensure_ascii=False)
            if name in ("noesis_gateway", "discover_capabilities", "invoke_capability"):
                return json.dumps(await self._bridge(name, arguments), ensure_ascii=False)
        except (BridgeError, RecordError) as exc:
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

    async def _exec(self, arguments: dict[str, Any]) -> str:
        argv = arguments.get("argv")
        timeout = arguments.get("timeout_s", 60)
        if not isinstance(argv, list) or not argv or any(not isinstance(a, str) for a in argv):
            raise ToolError("invalid_argv")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 600:
            raise ToolError("invalid_timeout")
        result = await self.sandbox.run(argv, timeout=float(timeout))
        return json.dumps({"exit_code": result.exit_code, "stdout": result.stdout, "stderr": result.stderr,
                           "timed_out": result.timed_out, "truncated": result.truncated})

    def _resolve(self, raw: Any) -> Path:
        if not isinstance(raw, str) or not raw or "\x00" in raw or Path(raw).is_absolute():
            raise ToolError("invalid_path")
        target = (self.workspace / raw).resolve()
        if target != self.workspace and self.workspace not in target.parents:
            raise ToolError("path_outside_workspace")
        return target

    def _fs(self, arguments: dict[str, Any]) -> str:
        op = arguments.get("op")
        target = self._resolve(arguments.get("path"))
        if op == "read":
            if not target.is_file():
                raise ToolError("not_a_file")
            data = target.read_bytes()
            return json.dumps({"content": data[:MAX_READ].decode(errors="replace"), "bytes": len(data),
                               "truncated": len(data) > MAX_READ})
        if op == "hash":
            if not target.is_file():
                raise ToolError("not_a_file")
            return json.dumps({"sha256": hashlib.sha256(target.read_bytes()).hexdigest()})
        if op == "list":
            if not target.is_dir():
                raise ToolError("not_a_directory")
            return json.dumps(sorted(p.name + ("/" if p.is_dir() else "") for p in target.iterdir()))
        if op == "write":
            content = arguments.get("content")
            if not isinstance(content, str) or len(content.encode()) > MAX_WRITE:
                raise ToolError("invalid_content")
            self.fence.check()  # never write after this worker generation was superseded
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
            return json.dumps({"written": len(content.encode())})
        raise ToolError("invalid_op")
