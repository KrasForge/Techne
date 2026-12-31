"""Worker lifecycle: register a generation, renew the heartbeat lease, serve /v1/worker."""

import asyncio
import contextlib
import hmac
import json
import time
import uuid
from collections.abc import Collection, Callable
from pathlib import Path
from typing import Any, Protocol

from praxis.api.asgi import Receive, Send
from praxis.executors.protocol import ExecutionRequest
from praxis.remote.asgi import WorkerApplication
from praxis.remote.heartbeat import WorkerCapabilities
from praxis.kernel.secrets import SecretProvider
from praxis.observability.redaction import RedactionPolicy
from praxis.observability.spans import ServerSpans, pattern
from praxis.remote.node import WorkerNode
from praxis.remote.secrets import WorkerSecrets
from praxis.remote.workers import Worker
from praxis.storage.sqlite import SQLiteStore
from praxis.transport.http import JSONTransport, TransportError
from praxis.workspaces.local import LocalWorkspaces

from praxis_harness.bridge import Connector
from praxis_harness.checkpoint import CheckpointError, CheckpointStore
from praxis_harness.playbooks import PlaybookError
from praxis_harness.executor import HUMAN_GATE_SIGNALS, MAX_TURNS, AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.github import GitHub
from praxis_harness.limits import Limits
from praxis_harness.metrics import HarnessMetrics
from praxis_harness.model import Model
from praxis_harness.playbooks import PlaybookLibrary
from praxis_harness.profiles import ProfileLibrary
from praxis_harness.repositories import Repositories
from praxis_harness.routing import Price
from praxis_harness.scrub import SecretScrubber

WORKER_FEATURES = frozenset({"dispatch", "events", "results", "cancel", "reconnect"})
NEWER_FEATURES = frozenset({"verdict", "quota"})  # advertised only to a kernel that knows them: an older one refuses the heartbeat
QUOTA_REPORT_S = 300.0  # the host counts a report as old after fifteen minutes; asking the programs is not free
STEER_ROUTE = "/v1/worker/steer"
PAUSE_ROUTE = "/v1/worker/pause"
METRICS_ROUTE = "/metrics"
PLAYBOOKS_ROUTE = "/v1/playbooks"
PAUSE_GRACE_S = 15.0
MOVED = 421  # a host with [worker_server] answers this on the port that workers used before
VERDICT_WAIT_S = 60.0  # how long after a result was fetched its verdict is still expected
ROUTE_WORDS = frozenset({"v1", "worker", "steer", "pause", "metrics", "playbooks"})
QUIET_PATHS = frozenset({"/v1/worker", METRICS_ROUTE})


class QuotaReporter(Protocol):
    """``praxis_harness.quota.SubscriptionPools``, which needs a Praxis with ``praxis.quota``."""

    changed: asyncio.Event
    governor: Any


class LedgerNode(WorkerNode):
    """Praxis's worker node, which also knows what the kernel still has to fetch.

    An execution is open from its dispatch until a poll has carried its result, so a worker that
    drains does not leave with a finished result nobody read. ``unjudged`` has the completed ones
    whose verdict is still to come, with the time until which it is expected.
    """

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.open: set[str] = set()
        self.unjudged: dict[str, float] = {}

    async def rpc(self, data: dict[str, Any], credential: str) -> dict[str, Any]:
        reply = await super().rpc(data, credential)
        if data.get("operation") == "dispatch" and not reply.get("duplicate"):
            self.open.add(str(reply["execution_id"]))
        elif data.get("operation") == "poll" and reply.get("result") is not None:
            execution_id = str(reply["execution_id"])
            if execution_id in self.open and reply["result"]["outcome"]["status"] == "completed":
                self.unjudged[execution_id] = time.monotonic() + VERDICT_WAIT_S
            self.open.discard(execution_id)
        elif data.get("operation") == "verdict":
            self.unjudged.pop(str(data["execution_id"]), None)
        return reply

    def expects_verdict(self) -> bool:
        now = time.monotonic()
        self.unjudged = {execution_id: until for execution_id, until in self.unjudged.items() if until > now}
        return bool(self.unjudged)


class HarnessApplication:
    """Praxis's ``/v1/worker`` endpoint, the fenced steering inbox at ``/v1/worker/steer`` and ``GET /metrics``."""

    def __init__(self, worker: "HarnessWorker", inner: WorkerApplication):
        self.worker = worker
        self.inner = inner

    async def __call__(self, scope: dict[str, Any], receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path") == METRICS_ROUTE:
            found = scope.get("method") == "GET"
            await send({"type": "http.response.start", "status": 200 if found else 405,
                        "headers": [(b"content-type", b"text/plain; version=0.0.4; charset=utf-8")]})
            await send({"type": "http.response.body", "body": self.worker.render_metrics().encode() if found else b""})
            return
        if scope["type"] == "http" and scope.get("path") == PLAYBOOKS_ROUTE:
            sent = {key.lower(): value for key, value in scope.get("headers", [])}
            status, found = self.worker.catalogue(sent.get(b"authorization", b"")) if scope.get("method") == "GET" \
                else (405, {"error": {"code": "method_not_allowed"}})
            await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": json.dumps(found).encode()})
            return
        if scope["type"] != "http" or scope.get("path") not in (STEER_ROUTE, PAUSE_ROUTE):
            await self.inner(scope, receive, send)
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > 64 * 1024:
                break
            if not message.get("more_body", False):
                break
        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        route = scope.get("path")
        try:
            if scope.get("method") != "POST" or len(body) > 64 * 1024:
                raise ValueError("invalid")
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError("object required")
            auth = headers.get(b"authorization", b"").decode()
            status, response = self.worker.pause_request(data, auth) if route == PAUSE_ROUTE \
                else self.worker.steer(data, auth)
        except (ValueError, UnicodeError, RecursionError):
            code = "invalid_pause_request" if route == PAUSE_ROUTE else "invalid_steering_request"
            status, response = 422, {"error": {"code": code}}
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": json.dumps(response).encode()})


class HarnessWorker:
    """One worker incarnation.

    ``registry`` reaches the Praxis ``RegistryRPC``. A restart re-registers with
    ``replace_generation``, which makes Praxis bump the generation and fence the previous
    incarnation. The local fence is revoked when the registry rejects a heartbeat (403/409, e.g.
    ``stale_worker_generation``) or when no heartbeat succeeds for ``lease_seconds``.
    """

    def __init__(self, worker_id: str, data_dir: Path, registry: JSONTransport, kernel_token: str,
                 model_for: Callable[[ExecutionRequest], Model | None], *, capacity: int = 1, locality: str = "",
                 heartbeat_seconds: float = 5.0, lease_seconds: float = 30.0,
                 clock: Callable[[], float] = time.monotonic, connectors: dict[str, Connector] | None = None,
                 secret_provider: SecretProvider | None = None, secret_bindings: dict[str, str] | None = None,
                 playbooks: PlaybookLibrary | None = None, prices: dict[str, Price] | None = None,
                 secret_hosts: dict[str, tuple[str, ...]] | None = None, scrubber: SecretScrubber | None = None,
                 limits: Limits = Limits(), profiles: ProfileLibrary | None = None,
                 catalogue_token: str | None = None, quota: QuotaReporter | None = None,
                 repositories: Repositories | None = None, granted_scopes: Collection[str] | None = None,
                 public_network: bool = False, github: GitHub | None = None, max_turns: int = MAX_TURNS, isolated_tools: Collection[str] = ()):
        if not kernel_token:
            raise ValueError("kernel_token_required")
        if not 0 < heartbeat_seconds < lease_seconds:
            raise ValueError("heartbeat_must_be_shorter_than_lease")
        self.worker_id = worker_id
        self.data_dir = data_dir
        self.registry = registry
        self.kernel_token = kernel_token
        self.model_for = model_for
        self.capacity = capacity
        self.locality = locality
        self.heartbeat_seconds = heartbeat_seconds
        self.lease_seconds = lease_seconds
        self.clock = clock
        self.connectors = dict(connectors or {})
        self.redaction = RedactionPolicy()
        self.secrets = WorkerSecrets(secret_provider, self.redaction) if secret_provider is not None else None
        self.secret_bindings = dict(secret_bindings or {})
        self.playbooks = playbooks
        self.prices = dict(prices or {})
        self.secret_hosts = dict(secret_hosts or {})
        self.scrubber = scrubber or SecretScrubber()
        self.scrubber.register(kernel_token)
        for connector in self.connectors.values():
            self.scrubber.register(connector.bearer)
        self.limits = limits
        self.profiles = profiles
        self.catalogue_token = catalogue_token
        self.repositories = repositories
        self.granted_scopes = granted_scopes
        self.public_network = public_network
        self.github = github
        self.max_turns = max_turns
        self.isolated_tools = isolated_tools
        self.scrubber.register(catalogue_token)
        self.quota = quota
        self.metrics = HarnessMetrics()
        self.incarnation = uuid.uuid4().hex
        self.sequence = 0
        self.renewed_at = 0.0
        self.worker: Worker | None = None
        self.fence: Fence | None = None
        self.executor: AgentExecutor | None = None
        self.node: LedgerNode | None = None
        self.features = WORKER_FEATURES
        self.draining = False
        self._beat = asyncio.Lock()
        self.store: SQLiteStore | None = None
        self._task: asyncio.Task[None] | None = None
        self._quota_task: asyncio.Task[None] | None = None

    @property
    def state_file(self) -> Path:
        return self.data_dir / "generation.json"

    async def register(self) -> Worker:
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        previous = json.loads(self.state_file.read_text()) if self.state_file.exists() else None
        body: dict[str, Any] = {"operation": "register", "worker_id": self.worker_id,
                                "incarnation": self.incarnation, "protocol_version": 1}
        if previous is not None and previous.get("worker_id") == self.worker_id:
            body["replace_generation"] = previous["generation"]
        reply = await self.registry.request("POST", "/v1/worker", body)
        worker = Worker(**reply["worker"])
        if worker.worker_id != self.worker_id or worker.incarnation != self.incarnation:
            raise ValueError("registry_identity_mismatch")
        self.state_file.write_text(json.dumps({"worker_id": worker.worker_id, "generation": worker.generation}))
        self.features = WORKER_FEATURES | (NEWER_FEATURES & await self._kernel_features())
        if self.quota is None:
            self.features -= {"quota"}
        self.worker = worker
        self.fence = Fence(worker.generation)
        workspaces = LocalWorkspaces(self.data_dir / "workspaces")
        self.store = SQLiteStore(self.data_dir / "worker.db")
        self.executor = self.build_executor(workspaces, CheckpointStore(self.store))
        self.node = LedgerNode(worker, self.store, workspaces,
                               {self.executor.name: self.executor}, self._authenticate,
                               secrets=self.secrets, redaction=self.redaction)
        self.renewed_at = self.clock()
        return worker

    async def _kernel_features(self) -> frozenset[str]:
        try:
            reply = await self.registry.request("POST", "/v1/worker", {"operation": "features"})
        except TransportError as exc:
            if exc.status == 409:  # unsupported_registry_operation: a kernel from before the question
                return frozenset()
            raise
        known = reply.get("features")
        return frozenset(f for f in known if isinstance(f, str)) if isinstance(known, list) else frozenset()

    def build_executor(self, workspaces: LocalWorkspaces, checkpoints: CheckpointStore) -> AgentExecutor:
        assert self.fence is not None
        if self.repositories is not None:
            self.repositories.sweep()
        return AgentExecutor(workspaces, self.fence, self.model_for, connectors=self.connectors,
                             secret_bindings=self.secret_bindings, redaction=self.redaction, checkpoints=checkpoints,
                             playbooks=self.playbooks, prices=self.prices, secret_hosts=self.secret_hosts,
                             scrubber=self.scrubber, metrics=self.metrics, limits=self.limits, profiles=self.profiles,
                             repositories=self.repositories, public_network=self.public_network, github=self.github, max_turns=self.max_turns,
                             isolated_tools=self.isolated_tools)

    def render_metrics(self) -> str:
        self.metrics.gauges = {"techne_runs_open": len(self.node.open) if self.node else 0,
                               "techne_draining": int(self.draining)}
        return self.metrics.render()

    def _authenticate(self, credential: str) -> bool:
        return isinstance(credential, str) and hmac.compare_digest(
            credential.encode(), f"Bearer {self.kernel_token}".encode())

    def catalogue(self, credential: bytes) -> tuple[int, dict[str, Any]]:
        """``GET /v1/playbooks``: for the kernel, or for a client whose token opens nothing else."""
        known = [f"Bearer {t}".encode() for t in (self.kernel_token, self.catalogue_token) if t]
        if not any([hmac.compare_digest(credential, k) for k in known]):
            return 403, {"error": {"code": "not_authorized"}}
        return 200, (self.profiles or ProfileLibrary()).catalogue(
            self.connectors, self.repositories.allow if self.repositories else (), self.granted_scopes)

    def pause_request(self, data: dict[str, Any], credential: str) -> tuple[int, dict[str, Any]]:
        """``POST /v1/worker/pause``: ``{process_id, generation, reason?, immediate?}`` for ``/park`` and
        human gates (``effect_release``, ``modulo_gate``)."""
        fenced = {"error": {"code": "worker_fenced"}}
        if not self._authenticate(credential):
            return 403, fenced
        if self.worker is None or self.fence is None or self.executor is None or self.fence.revoked \
                or data.get("generation") != self.worker.generation:
            return 409, fenced
        process_id = data.get("process_id")
        reason = data.get("reason", "park")
        immediate = data.get("immediate")
        if not isinstance(process_id, str) or not process_id \
                or not isinstance(reason, str) or not reason or len(reason) > 64 \
                or (immediate is not None and not isinstance(immediate, bool)):
            return 422, {"error": {"code": "invalid_pause_request"}}
        should_interrupt = immediate if immediate is not None else reason in HUMAN_GATE_SIGNALS
        attempt_id = self.executor.running_attempt(process_id)
        if attempt_id is None or not self.executor.pause(attempt_id, reason=reason, immediate=should_interrupt):
            return 409, {"error": {"code": "attempt_not_running"}}
        return 200, {"accepted": True, "attempt_id": attempt_id, "reason": reason,
                     "lands": "immediate" if should_interrupt else "next_turn_boundary"}

    def steer(self, data: dict[str, Any], credential: str) -> tuple[int, dict[str, Any]]:
        """``POST /v1/worker/steer``: ``{process_id, generation, action, ...}`` with the action ``steer``
        (``message``), ``pause`` / ``effect_release`` / ``modulo_gate``, ``playbook`` (``sha256``),
        ``phase`` (``phase``) or ``verdict`` (``approved``).

        An unauthorized caller gets 403 and a superseded generation (or a revoked fence) 409, both
        ``worker_fenced``. Guidance lands as a tail message at the next turn boundary; ``pause``
        and human-gate actions end the attempt with ``harness_paused`` and a stored checkpoint.
        """
        fenced = {"error": {"code": "worker_fenced"}}
        if not self._authenticate(credential):
            return 403, fenced
        if self.worker is None or self.fence is None or self.executor is None or self.fence.revoked \
                or data.get("generation") != self.worker.generation:
            return 409, fenced
        process_id, action = data.get("process_id"), data.get("action", "steer")
        if not isinstance(process_id, str) or not process_id:
            return 422, {"error": {"code": "invalid_steering_request"}}
        if action in ("pause", "effect_release", "modulo_gate"):
            raw_reason = data.get("reason") if action == "pause" else action
            if raw_reason is not None and (not isinstance(raw_reason, str) or not raw_reason or len(raw_reason) > 64):
                return 422, {"error": {"code": "invalid_steering_request"}}
            raw_immediate = data.get("immediate")
            if raw_immediate is not None and not isinstance(raw_immediate, bool):
                return 422, {"error": {"code": "invalid_steering_request"}}
            should_interrupt = raw_immediate if raw_immediate is not None else raw_reason in HUMAN_GATE_SIGNALS
            attempt_id = self.executor.running_attempt(process_id)
            if attempt_id is None or not self.executor.pause(
                    attempt_id, reason=raw_reason, immediate=should_interrupt):
                return 409, {"error": {"code": "attempt_not_running"}}
            reply: dict[str, Any] = {"accepted": True, "attempt_id": attempt_id,
                                     "lands": "immediate" if should_interrupt else "next_turn_boundary"}
            if raw_reason:
                reply["reason"] = raw_reason
            return 200, reply
        if action == "verdict" and isinstance(data.get("approved"), bool):
            self.metrics.verdict(process_id, data["approved"])
            return 200, {"accepted": True}
        if action not in ("steer", "playbook", "phase"):
            return 422, {"error": {"code": "invalid_steering_request"}}
        try:
            if action == "playbook":
                seq = self.executor.attach_playbook(process_id, data.get("sha256"))  # type: ignore[arg-type]
            elif action == "phase":
                seq = self.executor.set_phase(process_id, data.get("phase"))
            else:
                seq = self.executor.steer(process_id, data.get("message"))  # type: ignore[arg-type]
        except PlaybookError as exc:
            return 409, {"error": {"code": exc.code}}
        except CheckpointError as exc:
            return (422 if exc.code == "invalid_steering_message" else 409), {"error": {"code": exc.code}}
        return 200, {"accepted": True, "seq": seq, "lands": "next_turn_boundary"}

    def capabilities(self) -> WorkerCapabilities:
        assert self.executor is not None
        capacity = 0 if self.fence is None or self.fence.revoked or self.draining else self.capacity
        # Praxis fences a worker whose advertisement changes under the same version.
        return WorkerCapabilities((self.executor.descriptor,), frozenset({"local"}), capacity,
                                  self.locality, self.features, version=2 if self.draining else 1)

    async def heartbeat(self) -> bool:
        """Renew the lease once. Returns False once the fence is revoked."""
        async with self._beat:  # one at a time: Praxis refuses sequences that arrive out of order
            return await self._heartbeat()

    async def _heartbeat(self) -> bool:
        if self.worker is None or self.fence is None:
            raise RuntimeError("worker_not_registered")
        if self.fence.revoked:
            return False
        self.sequence += 1
        try:
            await self.registry.request("POST", "/v1/worker", {
                "operation": "heartbeat", "worker_id": self.worker.worker_id, "generation": self.worker.generation,
                "sequence": self.sequence, "capabilities": json.loads(self.capabilities().to_json())})
            self.renewed_at = self.clock()
        except TransportError as exc:
            if exc.status in (403, 409):
                self.fence.revoke("registry_rejected_heartbeat")
            elif self.clock() - self.renewed_at >= self.lease_seconds:
                self.fence.revoke("worker_api_moved" if exc.status == MOVED else "lease_expired")
        return not self.fence.revoked

    async def run_heartbeats(self) -> None:
        while await self.heartbeat():
            await asyncio.sleep(self.heartbeat_seconds)

    async def report_quota(self) -> None:
        """Tell the host what is left of the subscriptions. A report that is lost changes nothing here."""
        assert self.quota is not None and self.worker is not None
        self.quota.changed.clear()
        status = await self.quota.governor.status()
        with contextlib.suppress(TransportError):
            await self.registry.request("POST", "/v1/worker", {
                "operation": "quota", "worker_id": self.worker.worker_id, "generation": self.worker.generation, "status": status})

    async def run_quota_reports(self) -> None:
        assert self.quota is not None
        while self.fence is not None and not self.fence.revoked:
            await self.report_quota()
            await asyncio.sleep(min(self.heartbeat_seconds, QUOTA_REPORT_S))  # several changes make one report
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.quota.changed.wait(), QUOTA_REPORT_S)

    def app(self) -> ServerSpans:
        if self.node is None:
            raise RuntimeError("worker_not_registered")
        # Polls carry no trace and get no span; the dispatch does.
        return ServerSpans(HarnessApplication(self, WorkerApplication(self.node)), pattern(ROUTE_WORDS), QUIET_PATHS)

    async def drain(self, seconds: float) -> bool:
        """Stop taking work, and keep the lease until the kernel has every result.

        After ``seconds``, attempts still running are paused: each ends at its next turn boundary with
        ``harness_paused`` and a stored checkpoint. What is left of the time goes to verdicts still to
        come, for the metrics. Returns whether every result was handed over.
        """
        assert self.node is not None and self.executor is not None
        self.draining = True
        await self.heartbeat()  # capacity 0, now rather than at the next beat
        until = self.clock() + seconds
        if await self._handed_over(seconds):
            await self._judged(until)
            return True
        for dispatch in list(self.node.running.values()):
            self.executor.pause(dispatch.attempt_id)
        until = self.clock() + PAUSE_GRACE_S
        complete = await self._handed_over(PAUSE_GRACE_S)
        await self._judged(until)
        return complete

    async def _handed_over(self, seconds: float) -> bool:
        assert self.node is not None and self.fence is not None
        until = self.clock() + seconds
        while self.node.open and not self.fence.revoked and self.clock() < until:
            await asyncio.sleep(0.05)
        return not self.node.open

    async def _judged(self, until: float) -> None:
        assert self.node is not None and self.fence is not None
        while "verdict" in self.features and self.node.expects_verdict() and not self.fence.revoked and self.clock() < until:
            await asyncio.sleep(0.05)

    def start_heartbeats(self) -> None:
        self._task = asyncio.create_task(self.run_heartbeats())
        if "quota" in self.features:
            self._quota_task = asyncio.create_task(self.run_quota_reports())

    async def stop(self) -> None:
        for task in (self._task, self._quota_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        if self.fence is not None:
            self.fence.revoke("worker_stopped")
