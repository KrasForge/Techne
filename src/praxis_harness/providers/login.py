"""Claude Code or Antigravity as the model of a run, with the login of the owner instead of an API key.

Both are agents with a loop of their own. Here they only think: the tools they see are those of the harness, and each call
comes back as the tool call of one turn. The harness runs it, with its grants, limits, checkpoints and ledger, and the next
``complete`` hands over the result. One program runs for one attempt. After a resume, or when the harness has more to say
after an answer, a new one starts with the transcript.

The program runs in a sandbox with its login, its settings and a socket: no workspace, no secrets of the worker, and no tool
of its own. The network is open, because its model is there; a pool of ``praxis_harness.quota`` gets a proxy to the hosts of its
vendor instead, and no network.
"""

import asyncio
import contextlib
import json
import shutil
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from praxis_harness.egress import MOUNT, PROXY_ENV, EgressProxy
from praxis_harness.egress import RELAY as EGRESS_RELAY
from praxis_harness.model import ModelTurn, ToolCall
from praxis_harness.prefix import canonical
from praxis_harness.providers import relay
from praxis_harness.providers.base import USAGE_KEYS, ProviderError, StreamingModel

HOME = "/home/agent"
SOCKET = "/run/harness/tools.sock"
RELAY = "/run/harness/relay.py"
SERVER = "harness"
SETTINGS = "/run/harness/tools.json"
PROMPT = "/run/harness/system.md"
#: Antigravity runs as an agent without tools of its own. A rule cannot take its subagents away, only this can.
AGENT = f"""---
name: {SERVER}
description: Works with the tools of the harness.
mainAgent: true
subagent: false
tools: []
inheritMcp: true
---
Your tools come from the MCP server `{SERVER}`. Follow the rules in the first message.
"""
PROGRAMS = {"claude_code": "claude", "antigravity": "agy"}
#: What a program needs to start and to find its model. Nothing of the owner is there.
SYSTEM = ("/nix/store", "/usr", "/bin", "/lib", "/lib64", "/etc/static", "/etc/ssl", "/etc/pki", "/etc/ca-certificates",
          "/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/passwd")
DENIED = [f"{action}(*)" for action in ("read_file", "write_file", "command", "read_url", "execute_url")]
NOTE = (f"\n\nYour tools come from the MCP server `{SERVER}`; you have no others. Call one at a time. "
        "Your last message, without a tool call, is your answer.")
LINE_LIMIT = 64 * 1024 * 1024
OVERAGE = "provider_overage_billing"
#: A tool may wait for a person, so nothing here gives up before the harness does.
PATIENCE_MS = "86400000"
#: A program shortens its own conversation when it gets long, but it cannot do that with a first message.
RECORD_CHARS = 400_000
LEFT_OUT = "(left out here, because it was long ago; look again if you need it)"


def signed_in(login: str | None) -> Path:
    if not login or not Path(login).is_dir():
        raise ProviderError("provider_not_signed_in")
    return Path(login).resolve()


def transcript(messages: list[dict[str, Any]]) -> str:
    """The first message as it is. If the run has a past, that follows as a record of it."""
    first, *past = messages
    if not past:
        return str(first["content"])
    lines = [{k: v for k, v in m.items() if k != "tool_calls"}
             | ({"tool_calls": [{"name": c["name"], "arguments": c["arguments"]} for c in m["tool_calls"]]} if m.get("tool_calls") else {})
             for m in past]
    over = sum(len(canonical(line)) for line in lines) - RECORD_CHARS
    for line in lines:  # the oldest results first
        if over <= 0:
            break
        if line["role"] == "tool" and len(str(line["content"])) > len(LEFT_OUT):
            over -= len(canonical(line["content"])) - len(canonical(LEFT_OUT))
            line["content"] = LEFT_OUT
    return (f"{first['content']}\n\nThis run has already begun. Its record so far, one JSON object a line; do not repeat what is done, "
            "and go on from its end:\n" + "\n".join(canonical(line).decode() for line in lines))


def isolated(program: str, arguments: Sequence[str], binds: Sequence[str], proxy: Path | None = None) -> list[str]:
    """The program in its sandbox. With ``proxy``, the directory of an ``EgressProxy``, that is its only way out."""
    bwrap, found = shutil.which("bwrap"), shutil.which(program)
    if found is None or bwrap is None:
        raise ProviderError("provider_program_missing")
    binary, python = str(Path(found).resolve()), str(Path(sys.executable).resolve())
    shown = [*SYSTEM, str(Path(sys.base_prefix).resolve()), binary]
    network = ["--share-net"] if proxy is None else ["--ro-bind", str(proxy), MOUNT]
    relayed = [] if proxy is None else [python, "-I", "-S", "-c", EGRESS_RELAY]
    return [bwrap, "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            *(part for path in shown for part in ("--ro-bind-try", path, path)), *network, *binds,
            "--chdir", HOME, "--", *relayed, binary, *arguments]


def environment(extra: dict[str, str], proxied: bool) -> dict[str, str]:
    """All that a program sees. It starts from nothing, so an API key in the environment of the worker cannot reach it."""
    return {"PATH": "/usr/bin:/bin", "HOME": HOME, "LANG": "C.UTF-8", "TERM": "dumb", **(PROXY_ENV if proxied else {}), **extra}


class LoginModel(StreamingModel):
    """``hosts`` closes the network but for the hosts it accepts. ``subscription_only`` stops the program when it says that it
    has begun to use what is billed on top of the subscription."""

    def __init__(self, kind: str, model: str, *, token: str | None = None, login: str | None = None, program: str | None = None,
                 hosts: Callable[[str], bool] | None = None, subscription_only: bool = False, **kwargs: Any):
        super().__init__(model, **kwargs)
        self.hosts, self.subscription_only = hosts, subscription_only
        self.proxy: EgressProxy | None = None
        self.reset_at: float | None = None  # what the program last said about the end of a limit
        self.kind, self.token, self.login, self.program = kind, token, login, program or PROGRAMS[kind]
        self.process: asyncio.subprocess.Process | None = None
        self.server: asyncio.Server | None = None
        self.directory: tempfile.TemporaryDirectory[str] | None = None
        self.jobs: list[asyncio.Task[Any]] = []
        self.links: set[asyncio.StreamWriter] = set()
        self._forget()

    def _forget(self) -> None:
        self.turns: asyncio.Queue[ToolCall | str | ProviderError] = asyncio.Queue()
        self.waiting: dict[str, asyncio.Future[str]] = {}
        self.seen = 0
        self.calls = 0
        self.used: dict[str, dict[str, int]] = {}
        self.reported = dict.fromkeys(USAGE_KEYS, 0)

    def encode(self, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]]) -> tuple[Any, list[Any]]:
        return {"model": self.model, "system": system, "tools": tools}, list(messages)

    async def send(self, head: Any, messages: list[Any]) -> ModelTurn:
        try:
            if not self._answer(messages[self.seen:]):
                await self.aclose()
                await self._start(head, transcript(messages))
            self.seen = len(messages)
            event = await self.turns.get()
        except BaseException:
            await self.aclose()
            raise
        if isinstance(event, ToolCall):
            return ModelTurn("", (event,), self._usage())
        usage = self._usage()
        await self.aclose()
        if isinstance(event, ProviderError):
            raise event
        return ModelTurn(event, (), usage)

    def _answer(self, new: list[dict[str, Any]]) -> bool:
        """Hand the results of the last turn to the program that waits for them. False if there is none that does."""
        if self.process is None or not new or new[0]["role"] != "assistant":
            return False
        calls = [c["call_id"] for c in new[0].get("tool_calls", [])]
        results = {m["call_id"]: str(m["content"]) for m in new[1:] if m["role"] == "tool"}
        said = [str(m["content"]) for m in new[1:] if m["role"] == "user"]
        if not calls or any(c not in results or c not in self.waiting for c in calls):
            return False
        if said:  # steering joins the last result: there is no other way in while a call is open
            results[calls[-1]] += "\n\nA new message from the user, who can speak at any time:\n" + "\n\n".join(said)
        for call in calls:
            waiting = self.waiting.pop(call)
            if not waiting.done():
                waiting.set_result(results[call])
        return True

    async def _start(self, head: Any, prompt: str) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix="harness-login-")
        here = Path(self.directory.name)
        own = here / "home"
        own.mkdir()
        self.server = await asyncio.start_unix_server(
            lambda r, w: self._serve(r, w, head["tools"]), path=str(here / "tools.sock"), limit=LINE_LIMIT)
        arguments, extra, stdin, binds = self._settings(here, own, head["system"] + NOTE, head["tools"], prompt)
        binds += ["--bind", str(here / "tools.sock"), SOCKET, "--ro-bind", str(Path(relay.__file__).resolve()), RELAY]
        if self.hosts is not None:
            self.proxy = EgressProxy(self.hosts)
        command = isolated(self.program, arguments, binds, await self.proxy.start() if self.proxy is not None else None)
        self.process = await asyncio.create_subprocess_exec(
            *command, env=environment(extra, self.proxy is not None), limit=LINE_LIMIT,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        self.jobs = [asyncio.create_task(self._read(self.process, stdin.encode()))]

    def _settings(self, here: Path, own: Path, system: str, tools: list[dict[str, Any]], prompt: str,
                  ) -> tuple[list[str], dict[str, str], str, list[str]]:
        """Arguments, environment, standard input and mounts. The token is in the environment: arguments can be read by others."""
        servers = json.dumps({"mcpServers": {SERVER: {"command": str(Path(sys.executable).resolve()), "args": ["-I", "-S", RELAY, SOCKET]}}})
        chosen = [] if self.model == "default" else ["--model", self.model]
        if self.kind == "claude_code":
            home = own if self.token else signed_in(self.login)
            (here / "tools.json").write_text(servers)
            (here / "system.md").write_text(system)
            allowed = ",".join(f"mcp__{SERVER}__{t['name']}" for t in tools)
            return (["-p", "--output-format", "stream-json", "--verbose", "--no-session-persistence", "--setting-sources", "",
                     "--tools", "", "--strict-mcp-config", "--mcp-config", SETTINGS, "--allowedTools", allowed,
                     "--permission-mode", "dontAsk", "--disable-slash-commands", "--system-prompt-file", PROMPT, *chosen],
                    {**({"CLAUDE_CODE_OAUTH_TOKEN": self.token} if self.token else {}), "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                     "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "ENABLE_TOOL_SEARCH": "false", "MAX_MCP_OUTPUT_TOKENS": "200000",
                     "CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT": PATIENCE_MS},
                    prompt, ["--bind", str(home), HOME, "--ro-bind", str(here / "tools.json"), SETTINGS,
                             "--ro-bind", str(here / "system.md"), PROMPT])
        login = signed_in(self.login)
        rules: dict[str, Any] = {"permissions": {"allow": [f"mcp({SERVER}/{t['name']})" for t in tools], "deny": DENIED}}
        if self.subscription_only:
            rules["useAiCredits"] = False
        binds = ["--bind", str(login), HOME]
        # Over the files of the login, for this program only: runs side by side do not see each other's.
        for name, text in ((".gemini/config/mcp_config.json", servers), (".gemini/antigravity-cli/settings.json", json.dumps(rules)),
                           (".gemini/config/AGENTS.md", ""), (f".gemini/config/agents/{SERVER}.md", AGENT)):
            (login / name).parent.mkdir(parents=True, exist_ok=True)
            file = here / Path(name).name
            file.write_text(text)
            binds += ["--ro-bind", str(file), f"{HOME}/{name}"]
        # It has no system prompt of ours: the rules come first in its only message.
        said = {"event": "user", "message": {"content": f"{system}\n\n{prompt}"}}
        return (["--agent", SERVER, "--input-format", "stream-json", "--output-format", "stream-json", "--disable-slash-commands", *chosen],
                {"AGY_CLI_DISABLE_AUTO_UPDATE": "1", "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1"}, json.dumps(said) + "\n", binds)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, tools: list[dict[str, Any]]) -> None:
        """The tools of the harness over MCP: as much of the protocol as these two programs use."""
        self.links.add(writer)
        pending: set[asyncio.Task[None]] = set()

        async def reply(number: Any, method: str, params: dict[str, Any]) -> None:
            if method == "initialize":
                result: dict[str, Any] = {"protocolVersion": params.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
                                          "serverInfo": {"name": SERVER, "version": "1"}}
            elif method == "tools/list":
                # Claude Code would put a long answer into a file, which it has no tool to read here.
                result = {"tools": [{"name": t["name"], "description": t["description"], "inputSchema": t["input_schema"],
                                     "_meta": {"anthropic/maxResultSizeChars": 500000}} for t in tools]}
            elif method == "tools/call":
                self.calls += 1
                call = f"login_{id(self):x}_{self.calls}"
                self.waiting[call] = asyncio.get_running_loop().create_future()
                arguments = params.get("arguments")
                self.turns.put_nowait(ToolCall(call, str(params.get("name")), arguments if isinstance(arguments, dict) else {}))
                result = {"content": [{"type": "text", "text": await self.waiting[call]}]}
            else:
                result = {}
            writer.write(canonical({"jsonrpc": "2.0", "id": number, "result": result}) + b"\n")
            await writer.drain()

        try:
            while line := await reader.readline():
                said = json.loads(line)
                if "id" in said and "method" in said:
                    task = asyncio.create_task(reply(said["id"], said["method"], said.get("params") or {}))
                    pending.add(task)
                    task.add_done_callback(pending.discard)
        except (ValueError, OSError):
            pass  # the program ends without its tools, and says so
        finally:
            for task in pending:
                task.cancel()
            self.links.discard(writer)
            writer.close()

    async def _read(self, process: asyncio.subprocess.Process, stdin: bytes) -> None:
        assert process.stdin is not None and process.stdout is not None
        end: str | ProviderError | None = None
        try:
            with contextlib.suppress(OSError):
                process.stdin.write(stdin)
                await process.stdin.drain()
                process.stdin.close()
            while line := await process.stdout.readline():
                with contextlib.suppress(ValueError, AttributeError, TypeError, KeyError):
                    end = self._event(json.loads(line)) or end
                if isinstance(end, ProviderError) and end.code == OVERAGE:
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                    break
        except (OSError, ValueError):
            end = ProviderError("provider_stream_error")
        await process.wait()
        self.turns.put_nowait(end if end is not None else ProviderError(f"provider_program_ended:{process.returncode}"))

    def _event(self, said: dict[str, Any]) -> str | ProviderError | None:
        if self.kind == "claude_code":
            if said.get("type") == "rate_limit_event":
                info = said["rate_limit_info"]
                overage = info.get("isUsingOverage") is True
                if isinstance(reset := info.get("resetsAt"), (int, float)) and (overage or info.get("status") == "rejected"):
                    self.reset_at = float(reset)
                if self.subscription_only and overage:
                    return ProviderError(OVERAGE)
            elif said.get("type") == "assistant":
                self._count(said["message"]["id"], said["message"]["usage"])
            elif said.get("type") == "result":
                self.used = {}
                self._count("all", said.get("usage") or {})
                text = said.get("result")
                if said.get("is_error") or not isinstance(text, str):
                    return ProviderError("provider_program_error:" + " ".join(str(text or said.get("subtype")).split())[:200])
                return text
        elif said.get("event") == "step_update" and "usage" in said["step_update"]:
            self._count(str(said["step_update"]["step_index"]), said["step_update"]["usage"])
        elif said.get("event") == "result":
            result = said["result"]
            self.used = {}
            self._count("all", result.get("usage") or {})
            if result.get("status") != "SUCCESS":
                return ProviderError("provider_program_error:" + " ".join(str(result.get("error") or result.get("status")).split())[:200])
            return str(result.get("response", "")).strip()
        return None

    def _count(self, step: str, usage: dict[str, Any]) -> None:
        names = {"cache_read_input_tokens": "cache_read_tokens"} if self.kind == "antigravity" else {}
        self.used[step] = {k: v for k in USAGE_KEYS if isinstance(v := usage.get(names.get(k, k), 0), int)}

    def _usage(self) -> dict[str, int]:
        """What was used since the last turn. The end of a program corrects what its steps have said."""
        total = {k: max(sum(u.get(k, 0) for u in self.used.values()), self.reported[k]) for k in USAGE_KEYS}
        new = {k: total[k] - self.reported[k] for k in USAGE_KEYS}
        self.reported = total
        return new

    async def aclose(self) -> None:
        """Stop the program. The harness does this when a run ends, however it ends."""
        process, server, directory, jobs, proxy = self.process, self.server, self.directory, self.jobs, self.proxy
        self.process = self.server = self.directory = self.proxy = None
        self.jobs = []
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
        for job in jobs:
            job.cancel()
        if server is not None:
            server.close()
        for link in list(self.links):
            link.close()
        for waiting in self.waiting.values():
            waiting.cancel()
        if process is not None:
            await process.wait()
        if proxy is not None:
            await proxy.aclose()
        if directory is not None:
            directory.cleanup()
        self._forget()
