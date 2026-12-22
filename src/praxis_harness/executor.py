"""Agent executor with hard cancel: the run task owns the model stream and every sandbox child."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from praxis.executors.features import ExecutorFeatures
from praxis.executors.outcomes import Outcome, OutcomeStatus
from praxis.executors.protocol import Checkpoint, CheckpointResult, ControlResult, ExecutionRequest
from praxis.observability.redaction import RedactionPolicy
from praxis.storage.sqlite import SQLiteStore
from praxis.workspaces.local import LocalWorkspaces
from praxis.workspaces.protocol import WorkspaceHandle

from praxis_harness.authority import GrantView
from praxis_harness.bridge import Bridge, Connector
from praxis_harness.checkpoint import CheckpointError, CheckpointStore, RunSnapshot, workspace_digest
from praxis_harness.egress import EgressProxy, Phantom
from praxis_harness.fanout import INSTRUCTION, MAX_LANES, OutputError, parse_output, reduce_lanes, validator
from praxis_harness.fence import Fence, FenceRevoked
from praxis_harness.model import Model
from praxis_harness.playbooks import PlaybookError, PlaybookLibrary, compose
from praxis_harness.prefix import PrefixMutationError, freeze_head
from praxis_harness.routing import Price, RoutingError, harness_options
from praxis_harness.sandbox import Sandbox
from praxis_harness.scrub import SecretScrubber
from praxis_harness.spill import prune
from praxis_harness.telemetry import TELEMETRY_DIR, TurnTelemetry, cache_hit_ratio
from praxis_harness.tools import TOOL_SCHEMAS, ToolError, WorkspaceTools

SYSTEM_PROMPT = ("You are a Praxis worker. Complete the objective using the workspace tools. "
                 "Work only inside the staging workspace; your result is verified independently before it is committed.")
CANCEL_GRACE_S = 0.2
KEEP_ARTIFACTS = 4 * 1024 * 1024  # Praxis refuses a workspace bundle over 8 MiB, results included


def _loop_running() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


class AgentExecutor:
    """Praxis ``Executor`` running a tool-using model loop inside the staging Workspace.

    Advertises ``cancel``, ``streaming``, ``isolation``, ``checkpoint`` and ``restore``. ``cancel``
    SIGKILLs every Bubblewrap child and cancels the run task, which aborts the in-flight model
    request; it returns once the task has finished or ``CANCEL_GRACE_S`` has passed. Fence
    revocation cancels every attempt.

    Every turn boundary is checkpointed (HARNESS-05). ``pause`` (or Praxis ``checkpoint``) ends the
    attempt at the next boundary with ``harness_paused``; a dispatch with
    ``metadata.harness.resume = true`` (or Praxis ``restore``) continues from it after verifying
    the frozen head and the workspace digest. Steering messages join the transcript tail at the next
    boundary.
    """

    name = "harness"

    def __init__(self, workspaces: LocalWorkspaces, fence: Fence, model_for: Callable[[ExecutionRequest], Model | None],
                 *, max_turns: int = 32, max_output: int = 64 * 1024,
                 sandbox_for: Callable[[ExecutionRequest, Any], Sandbox] | None = None,
                 connectors: dict[str, Connector] | None = None, secret_bindings: dict[str, str] | None = None,
                 redaction: RedactionPolicy | None = None, checkpoints: CheckpointStore | None = None,
                 playbooks: PlaybookLibrary | None = None, prices: dict[str, Price] | None = None,
                 secret_hosts: dict[str, tuple[str, ...]] | None = None, scrubber: SecretScrubber | None = None):
        self.workspaces = workspaces
        self.fence = fence
        self.model_for = model_for
        self.max_turns = max_turns
        self.max_output = max_output
        self.secret_bindings = dict(secret_bindings or {})
        self.redaction = redaction or RedactionPolicy()
        self.secrets: Callable[[ExecutionRequest, dict[str, str]], dict[str, str]] | None = None
        self.sandbox_for = sandbox_for or self._sandbox
        self.connectors = dict(connectors or {})
        self.reporter: Callable[[str, str, dict[str, int]], None] | None = None
        self.requester: Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None
        self.requests: dict[str, ExecutionRequest] = {}
        self.tasks: dict[str, asyncio.Task[Outcome]] = {}
        self.sandboxes: dict[str, Sandbox] = {}
        self.cancelled: set[str] = set()
        self.usage: dict[str, list[dict[str, int]]] = {}
        self.checkpoints = checkpoints or CheckpointStore(SQLiteStore(workspaces.root / "checkpoints.db"))
        self.playbooks = playbooks or PlaybookLibrary()
        self.prices = dict(prices or {})
        self.secret_hosts = dict(secret_hosts or {})
        self.scrubber = scrubber or SecretScrubber()
        self.tools: dict[str, WorkspaceTools] = {}
        self.pausing: set[str] = set()
        self.snapshots: dict[str, RunSnapshot] = {}
        fence.on_revoke(self._revoked)

    def _sandbox(self, request: ExecutionRequest, path: Any) -> Sandbox:
        grants = GrantView.from_json(request.authority_json)
        phantoms = self._phantoms(request)
        # A handle only works through the proxy, so a process with secrets gets the proxy for "*" as well.
        proxied = grants.names_hosts() or (bool(phantoms) and grants.allows_network())
        return Sandbox(path, network=grants.allows_network() and not proxied,
                       environment={variable: phantom.handle for variable, phantom in phantoms.items()},
                       egress=EgressProxy(grants.allows_host, phantoms=phantoms.values()) if proxied else None)

    @property
    def descriptor(self) -> ExecutorFeatures:
        return ExecutorFeatures(self.name, frozenset({"cancel", "streaming", "isolation", "resource_reporting",
                                                      "checkpoint", "restore"}))

    def system_prompt(self, request: ExecutionRequest) -> str:
        """The frozen constitution plus the run's pinned playbooks (HARNESS-06), identical every turn."""
        return compose(SYSTEM_PROMPT, self.playbooks.resolve(harness_options(request).get("playbooks")))

    def tool_schemas(self, request: ExecutionRequest) -> list[dict[str, Any]]:
        return TOOL_SCHEMAS

    def bind_secrets(self, resolver: Callable[[ExecutionRequest, dict[str, str]], dict[str, str]]) -> None:
        """Praxis ``SecretConsumer``. The values stay here: a sandboxed command only gets handles."""
        self.secrets = resolver

    def _phantoms(self, request: ExecutionRequest) -> dict[str, Phantom]:
        """The granted secrets as variable -> handle (TECHNE-205). One without hosts could never be used."""
        if self.secrets is None or not self.secret_bindings:
            return {}
        phantoms = {}
        for variable, value in self.secrets(request, self.secret_bindings).items():
            self.scrubber.register(value)
            hosts = self.secret_hosts.get(self.secret_bindings[variable])
            if not hosts:
                raise ValueError("secret_hosts_not_configured")
            phantoms[variable] = Phantom.issue(value, hosts)
        return phantoms

    def bind_kernel_requests(self, requester: Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any]]]) -> None:
        """Praxis ``KernelRequests``: delegate_subprocess asks the kernel for a child process."""
        self.requester = requester

    def bind_usage_reporter(self, reporter: Callable[[str, str, dict[str, int]], None]) -> None:
        """Praxis ``UsageReporting``: per-turn usage goes to the kernel as ``worker.usage`` events."""
        self.reporter = reporter

    async def start(self, request: ExecutionRequest, snapshot: RunSnapshot | None = None) -> ControlResult:
        if request.attempt_id in self.requests:
            same = self.requests[request.attempt_id] == request
            return ControlResult(True, same, "duplicate" if same else "identity_conflict")
        if self.fence.revoked:
            return ControlResult(True, False, "worker_fenced")
        handle = WorkspaceHandle(request.workspace_id, request.process_id, "local")
        path = self.workspaces.path_for(handle, request.process_id)
        if request.workspace_path.resolve() != path:
            return ControlResult(True, False, "workspace_mismatch")
        try:
            grants = GrantView.from_json(request.authority_json)
        except ValueError:
            return ControlResult(True, False, "invalid_authority_view")
        try:
            # Everything that can be wrong with the request fails closed before turn 1.
            prefix = freeze_head(self.system_prompt(request), self.tool_schemas(request))
            model = self.model_for(request)
        except (PlaybookError, RoutingError) as exc:
            return ControlResult(True, False, exc.code)
        except PrefixMutationError:
            return ControlResult(True, False, "prompt_prefix_mutated")
        if model is None:
            return ControlResult(True, False, "model_unavailable")
        try:
            sandbox = self.sandbox_for(request, path)
            sandbox.command(["true"])  # fail closed when Bubblewrap is unavailable
        except ValueError as exc:
            reason = str(exc) if str(exc).startswith(("secret_", "invalid_secret")) else "isolation_unavailable"
            return ControlResult(True, False, reason)
        options = request.spec.metadata.get("harness", {})
        try:
            if snapshot is None and isinstance(options, dict) and options.get("resume") is True:
                snapshot = self.checkpoints.load(request.process_id)
                if snapshot is None:
                    return ControlResult(True, False, "checkpoint_not_found")
            if snapshot is not None:
                if snapshot.process_id != request.process_id:
                    raise CheckpointError("checkpoint_integrity_failed", "process")
                # Verified before any model request: same frozen head, same workspace bytes.
                snapshot.verify(prefix, path)
                prime = getattr(model, "prime", None)
                if prime is not None:
                    prime(self.system_prompt(request), self.tool_schemas(request), list(snapshot.messages))
        except (CheckpointError, PrefixMutationError):
            return ControlResult(True, False, "checkpoint_integrity_failed")
        self.requests[request.attempt_id] = request
        self.sandboxes[request.attempt_id] = sandbox
        bridge = Bridge(self.connectors, grants, self.fence) if self.connectors else None
        async def delegate(arguments: dict[str, Any]) -> dict[str, Any]:
            return await self._delegate(request.attempt_id, arguments, path)
        tools = WorkspaceTools(path, sandbox, self.fence, bridge, delegate if self.requester else None,
                               scrubber=self.scrubber)
        self.tools[request.attempt_id] = tools
        # A fresh run starts after every steer journaled so far (earlier attempts' guidance), fixed now so a
        # steer arriving right after start() is never skipped.
        cursor = snapshot.steer_seq if snapshot is not None else max(
            (seq for seq, _ in self.checkpoints.steers_after(request.process_id, 0)), default=0)
        self.tasks[request.attempt_id] = asyncio.create_task(self._run(request, model, tools, prefix, snapshot, cursor))
        return ControlResult(True, True, "restored" if snapshot is not None else "started")

    async def _run(self, request: ExecutionRequest, model: Model, tools: WorkspaceTools, prefix: str,
                   snapshot: RunSnapshot | None = None, steer_seq: int = 0) -> Outcome:
        system, schemas = self.system_prompt(request), self.tool_schemas(request)
        if snapshot is None:
            messages: list[dict[str, Any]] = [{"role": "user", "content": json.dumps(self.scrubber.scrub(
                {"objective": request.spec.objective, "inputs": request.spec.inputs}), sort_keys=True)}]
            done = 0
        else:
            messages, done = list(snapshot.messages), snapshot.turn
        try:
            while done < self.max_turns:
                self.fence.check()
                # Turn boundary: steering joins the tail, then the state is checkpointed.
                for steer_seq, body in self.checkpoints.steers_after(request.process_id, steer_seq):
                    messages.append({"role": "user", "content": self.scrubber.text(body)})
                if request.attempt_id in self.pausing:
                    prune(tools.workspace, KEEP_ARTIFACTS)  # before the digest that a resume has to match
                boundary = RunSnapshot(request.process_id, done, prefix, tuple(messages),
                                       workspace_digest(tools.workspace), steer_seq)
                self.fence.check()  # never persist state after this generation was superseded
                self.checkpoints.save(boundary)
                self.snapshots[request.attempt_id] = boundary
                if request.attempt_id in self.pausing:
                    return Outcome(OutcomeStatus.PARTIAL, "harness_paused", stdout=json.dumps(
                        {"turn": done, "prefix_sha256": prefix, "workspace_sha256": boundary.workspace_sha256}))
                turn = await model.complete(system, schemas, messages)
                done += 1
                self.usage.setdefault(request.attempt_id, []).append(dict(turn.usage))
                self._telemetry(request, model, tools, done, turn.usage, len(turn.tool_calls), not turn.tool_calls)
                # The transcript is scrubbed; the calls run with the arguments the model gave.
                text = self.scrubber.text(turn.text)
                messages.append({"role": "assistant", "content": text, "tool_calls": [
                    {"call_id": c.call_id, "name": c.name, "arguments": self.scrubber.scrub(c.arguments)}
                    for c in turn.tool_calls]})
                if not turn.tool_calls:
                    prune(tools.workspace, KEEP_ARTIFACTS)
                    return Outcome(OutcomeStatus.COMPLETED, "harness_completed", stdout=text[: self.max_output])
                for call in turn.tool_calls:
                    try:
                        content = await tools.call(call.name, call.arguments)
                    except ToolError as exc:
                        content = json.dumps({"error": exc.code})
                    messages.append({"role": "tool", "call_id": call.call_id, "name": call.name, "content": content})
            prune(tools.workspace, KEEP_ARTIFACTS)
            return Outcome(OutcomeStatus.PARTIAL, "harness_turn_limit")
        except PrefixMutationError as exc:
            tools.sandbox.kill_all()
            return Outcome(OutcomeStatus.FAILED, "prompt_prefix_mutated", stderr=exc.where)
        except FenceRevoked as exc:
            return Outcome(OutcomeStatus.PARTIAL, "worker_fenced", stderr=exc.reason)
        except asyncio.CancelledError:
            tools.sandbox.kill_all()
            if self.fence.revoked:
                return Outcome(OutcomeStatus.PARTIAL, "worker_fenced", stderr=self.fence.reason or "")
            return Outcome(OutcomeStatus.CANCELLED, "harness_cancelled")
        except Exception:
            tools.sandbox.kill_all()
            return Outcome(OutcomeStatus.UNAVAILABLE, "harness_model_error", retryable=True)
        finally:
            tools.closed = True
            if tools.bridge is not None:
                try:
                    await tools.bridge.aclose()
                except BaseException:  # noqa: BLE001 - closing must not mask the outcome
                    pass
            try:
                await tools.sandbox.aclose()
            except BaseException:  # noqa: BLE001 - closing must not mask the outcome
                pass

    def _telemetry(self, request: ExecutionRequest, model: Model, tools: WorkspaceTools, turn: int,
                   usage: dict[str, int], tool_calls: int, final: bool) -> None:
        """Report one turn as a ``worker.usage`` event and append its record under ``.praxis/telemetry/``."""
        options = harness_options(request)
        label = str(getattr(model, "label", None) or options.get("model") or type(model).__name__)
        price = self.prices.get(label)
        outputs = tuple(sorted(p.relative_to(tools.workspace).as_posix() for p in tools.workspace.rglob("*")
                               if p.is_file() and not p.relative_to(tools.workspace).as_posix().startswith(".praxis/"))
                        ) if final else ()
        record = TurnTelemetry(request.process_id, request.attempt_id, turn, str(options.get("task_class", "")), label,
                               cache_hit_ratio(usage), price.cost_usd(usage) if price else 0.0, dict(usage),
                               tuple(p.ref for p in self.playbooks.resolve(options.get("playbooks"))),
                               final=final, outputs=outputs)
        self.fence.check()
        log = tools.workspace / TELEMETRY_DIR / f"{request.attempt_id}.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as handle:
            handle.write(record.to_json() + "\n")
        if self.reporter is None:
            return
        cache_read = usage.get("cache_read_input_tokens", 0)
        cache_write = usage.get("cache_creation_input_tokens", 0)
        values = {"tokens": usage.get("input_tokens", 0) + usage.get("output_tokens", 0) + cache_read + cache_write,
                  "tool_calls": tool_calls, "cache_read_input_tokens": cache_read,
                  "cache_creation_input_tokens": cache_write}
        if price is not None:
            values["cost_microusd"] = round(record.cost_usd * 1_000_000)
        try:
            self.reporter(request.attempt_id, record.usage_id, values)
        except ValueError:
            pass  # not running under a Praxis worker node (or already terminal)

    async def _delegate(self, attempt_id: str, arguments: dict[str, Any], workspace: Path) -> dict[str, Any]:
        """One child process, or a fan-out of up to ``MAX_LANES`` in parallel (TECHNE-204)."""
        lanes = arguments.get("lanes")
        if lanes is None:
            return await self._child(attempt_id, arguments, arguments.get("budget_fraction", 0.25))
        if not isinstance(lanes, list) or not 1 <= len(lanes) <= MAX_LANES or "objective" in arguments \
                or not all(isinstance(lane, dict) for lane in lanes):
            raise ToolError("invalid_delegation")
        fraction = arguments.get("budget_fraction", 0.5)
        if isinstance(fraction, bool) or not isinstance(fraction, (int, float)) or not 0 < fraction <= 0.5:
            raise ToolError("invalid_delegation")
        # What the call says once holds for every lane that does not say otherwise.
        shared = {k: arguments[k] for k in ("inputs", "capabilities", "output_schema") if k in arguments}
        for lane in lanes:
            if "output_schema" not in {**shared, **lane}:
                raise ToolError("lanes_need_an_output_schema")

        async def run(lane: dict[str, Any]) -> dict[str, Any]:
            try:
                reply = await self._child(attempt_id, {**shared, **lane}, fraction / len(lanes))
                return reply if "output" in reply else {"error": reply.get("reason", "not_approved")}
            except ToolError as exc:
                return {"error": exc.code}

        tasks = [asyncio.create_task(run(lane)) for lane in lanes]
        try:
            replies = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
        return reduce_lanes(self.scrubber.scrub(replies), workspace, self.fence)

    async def _child(self, attempt_id: str, arguments: dict[str, Any], fraction: Any) -> dict[str, Any]:
        """Ask the kernel for a child process. Only its verified answer comes back to the transcript."""
        assert self.requester is not None
        objective, inputs = arguments.get("objective"), arguments.get("inputs", {})
        if not isinstance(objective, str) or not objective.strip() or not isinstance(inputs, dict):
            raise ToolError("invalid_delegation")
        checker = None
        if "output_schema" in arguments:
            try:
                checker = validator(arguments["output_schema"])
            except OutputError as exc:
                raise ToolError(exc.code) from None
            objective, inputs = objective + INSTRUCTION, {**inputs, "output_schema": arguments["output_schema"]}
        capabilities = []
        for raw in arguments.get("capabilities", []):
            parts = raw.split(":", 2) if isinstance(raw, str) else []
            if len(parts) != 3 or not all(parts):
                raise ToolError("invalid_capability")  # "<resource>:<action[,action]>:<scope>"
            capabilities.append({"resource": parts[0], "actions": parts[1].split(","), "scope": parts[2]})
        self.fence.check()
        reply = await self.requester(attempt_id, "spawn", {
            "objective": objective, "inputs": inputs, "capabilities": capabilities,
            "budget_fraction": fraction})
        if "error" in reply:
            raise ToolError(str(reply["error"]))
        if checker is not None and reply.get("approved"):
            try:
                output = parse_output(str(reply.get("summary", "")), checker)
            except OutputError as exc:
                raise ToolError(exc.code) from None
            return {"child_id": reply["child_id"], "state": reply["state"], "approved": True, "output": output}
        keep = ("child_id", "state", "approved", "summary", "artifacts") if reply.get("approved") else \
            ("child_id", "state", "approved", "reason")
        return {key: reply[key] for key in keep if key in reply}

    def cache_summary(self, attempt_id: str) -> dict[str, int]:
        """Summed provider usage for an attempt, in the four normalized keys."""
        total: dict[str, int] = {}
        for usage in self.usage.get(attempt_id, []):
            for key, value in usage.items():
                total[key] = total.get(key, 0) + value
        return total

    async def collect_result(self, attempt_id: str) -> Outcome:
        task = self.tasks.get(attempt_id)
        if task is None:
            return Outcome(OutcomeStatus.UNAVAILABLE, "attempt_not_found")
        return await asyncio.shield(task)

    async def cancel(self, attempt_id: str) -> ControlResult:
        task = self.tasks.get(attempt_id)
        if task is None:
            return ControlResult(True, False, "attempt_not_found")
        if task.done():
            return ControlResult(True, False, "already_terminal")
        self.cancelled.add(attempt_id)
        self._abort(attempt_id)
        await asyncio.wait({task}, timeout=CANCEL_GRACE_S)
        return ControlResult(True, True, "cancelled")

    def _abort(self, attempt_id: str) -> None:
        self.sandboxes[attempt_id].kill_all()
        bridge = self.tools[attempt_id].bridge
        if bridge is not None:
            bridge.abort()
        self.tasks[attempt_id].cancel()

    def _revoked(self, reason: str) -> None:
        current = asyncio.current_task() if _loop_running() else None
        for attempt_id, task in self.tasks.items():
            if task.done():
                continue
            if task is current:
                # Revoked from inside this run: its next fence check ends it with worker_fenced.
                self.sandboxes[attempt_id].kill_all()
            else:
                self._abort(attempt_id)

    async def signal(self, attempt_id: str, signal: str) -> ControlResult:
        return ControlResult(False, False, "signal_unavailable")

    def running_attempt(self, process_id: str) -> str | None:
        for attempt_id, request in self.requests.items():
            if request.process_id == process_id and not self.tasks[attempt_id].done():
                return attempt_id
        return None

    def steer(self, process_id: str, message: str) -> int:
        """Journal guidance for a process; it joins the transcript tail at the next turn boundary
        (of the running attempt, or of the attempt that resumes its checkpoint)."""
        self.fence.check()
        if self.running_attempt(process_id) is None and self.checkpoints.load(process_id) is None:
            raise CheckpointError("process_not_found")
        return self.checkpoints.steer(process_id, message)

    def attach_playbook(self, process_id: str, ref: str) -> int:
        """Attach a pinned playbook mid-run: an immutable tail message, so the frozen head never changes."""
        self.fence.check()
        playbook, = self.playbooks.resolve([ref])
        if self.running_attempt(process_id) is None and self.checkpoints.load(process_id) is None:
            raise CheckpointError("process_not_found")
        return self.checkpoints.attach(process_id, playbook.attachment())

    def pause(self, attempt_id: str) -> bool:
        task = self.tasks.get(attempt_id)
        if task is None or task.done():
            return False
        self.pausing.add(attempt_id)
        return True

    async def checkpoint(self, attempt_id: str) -> CheckpointResult:
        """Pause at the next turn boundary and return that boundary's checkpoint."""
        if not self.pause(attempt_id):
            return CheckpointResult(ControlResult(True, False, "attempt_not_running"))
        outcome = await asyncio.shield(self.tasks[attempt_id])
        snapshot = self.snapshots.get(attempt_id)
        if outcome.reason != "harness_paused" or snapshot is None:
            return CheckpointResult(ControlResult(True, False, outcome.reason))
        request = self.requests[attempt_id]
        return CheckpointResult(ControlResult(True, True, "checkpointed"),
                                Checkpoint(self.name, request.process_id, attempt_id, snapshot.to_bytes()))

    async def restore(self, request: ExecutionRequest, checkpoint: Checkpoint) -> ControlResult:
        try:
            snapshot = RunSnapshot.from_bytes(checkpoint.payload)
        except CheckpointError:
            return ControlResult(True, False, "checkpoint_integrity_failed")
        if checkpoint.process_id != request.process_id:
            return ControlResult(True, False, "checkpoint_integrity_failed")
        return await self.start(request, snapshot)
