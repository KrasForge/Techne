"""Subscription pools as the models of a run (``[quota]`` in the worker's configuration).

``praxis.quota`` decides which pool serves a turn; this module runs it. A pool is one of the vendors' own programs in the
sandbox of ``providers.login``, with one login, a proxy to that vendor's hosts and no other network, or the local model behind
a Unix socket. A run that names ``metadata.harness.task_class`` follows the waterfall of that class. Between two turns it can
move to another pool: the new program starts with the transcript. If no pool has room, the run ends with ``quota_parked``
and its checkpoint, and the kernel dispatches it again when the first window has been reset.

``metadata.harness.enclave`` is the custody enclave. Anything but ``internal_eng`` never starts a cloud program.
"""

import asyncio
import contextlib
import fcntl
import os
import re
import tempfile
import time
from collections.abc import AsyncIterator, Callable, Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from praxis.executors.protocol import ExecutionRequest
from praxis.quota import CustodyEgressDenied, Grant, Parked, Pool, QuotaGovernor, QuotaUnavailable, RouterPolicy
from praxis.quota.ledger import QuotaLedger
from praxis.quota.policy import CLOUD_ENCLAVE
from praxis.quota.probes import limit_reached

from praxis_harness.authority import GrantView
from praxis_harness.egress import EgressProxy
from praxis_harness.model import Model, ModelTurn
from praxis_harness.prefix import PrefixGuard
from praxis_harness.providers.base import Limits, ProviderError, QuotaParked
from praxis_harness.providers.login import HOME, OVERAGE, LoginModel, environment, isolated, signed_in
from praxis_harness.providers.openai_chat import OpenAIChatModel
from praxis_harness.routing import RoutingError, harness_options
from praxis_harness.tracing import TracedClient
from techne.harness.telemetry import RESTRICTED_CUSTODY_CLASSES

HOST_METADATA = "praxis.quota"  # written by the kernel, which removes it from what a client submits
PROBE_TIMEOUT_S = 30.0
LOCK_POLL_S = 0.5
SIGNED_OUT_S = 600.0  # then the login is tried again: somebody may have renewed it
KINDS = {"claude_cli": "claude_code", "agy_cli": "antigravity"}
CLAUDE_USAGE = ("-p", "/usage", "--output-format", "json", "--no-session-persistence", "--setting-sources", "", "--tools", "",
                "--strict-mcp-config")
#: Where each program finds its model and renews its login. Updates, logs and pictures stay out.
CLAUDE_HOSTS = frozenset({"api.anthropic.com", "claude.ai", "platform.claude.com", "console.anthropic.com"})
GOOGLE_HOSTS = frozenset({"accounts.google.com", "oauth2.googleapis.com", "www.googleapis.com", "aicode.googleapis.com",
                          "play.googleapis.com"})


def claude_host(host: str) -> bool:
    return host in CLAUDE_HOSTS


def google_host(host: str) -> bool:
    return host in GOOGLE_HOSTS or host in ("cloudcode-pa.googleapis.com", "daily-cloudcode-pa.googleapis.com")


HOSTS: dict[str, Callable[[str], bool]] = {"claude_cli": claude_host, "agy_cli": google_host}


@dataclass(frozen=True)
class QuotaConfig:
    policy: Path
    default_task_class: str | None = None
    claude_token: str | None = None  # from `claude setup-token`; without it, the login in the pool's cred_dir
    heavy_lock: Path = Path("/run/oikos/locks/heavy_solver.flock")


class SubscriptionPools:
    """The governor with its programs: one for a worker, shared by all its runs."""

    def __init__(self, config: QuotaConfig, data_dir: Path, *, local_ready: Callable[[Pool], bool] | None = None):
        self.config = config
        self.governor = QuotaGovernor(RouterPolicy.load(config.policy), QuotaLedger(data_dir / "quota.db"), self.usage,
                                      local_ready=local_ready)
        if config.default_task_class is not None and config.default_task_class not in self.governor.policy.waterfalls:
            raise ValueError(f"quota.default_task_class: {config.default_task_class} has no waterfall")
        self.changed = asyncio.Event()
        self.signed_out: dict[str, float] = {}  # by login directory, until when it is not tried

    async def usage(self, pool: Pool) -> str:
        """What the program itself says about its limits. It takes no turn. Raises if nobody is signed in."""
        if time.monotonic() < self.signed_out.get(pool.cred_dir, 0.0):
            raise ProviderError("provider_not_signed_in")
        claude = pool.adapter == "claude_cli"
        code, said = await self._ask(pool, CLAUDE_USAGE if claude else ("usage", "--json"))
        if not said.strip():
            raise ProviderError(f"provider_program_ended:{code}")
        # Without a login Claude Code answers all the same, only without the limits.
        if claude and not self.config.claude_token and "Current session" not in said and (await self._ask(pool, ("auth", "status")))[0]:
            raise ProviderError("provider_not_signed_in")
        return said

    async def _ask(self, pool: Pool, arguments: tuple[str, ...]) -> tuple[int | None, str]:
        claude = pool.adapter == "claude_cli"
        token = self.config.claude_token if claude else None
        proxy = EgressProxy(HOSTS[pool.adapter])
        with tempfile.TemporaryDirectory(prefix="harness-usage-") as empty:
            home = Path(empty) if token else signed_in(pool.cred_dir)
            extra = {"CLAUDE_CODE_OAUTH_TOKEN": token} if token else {} if claude else {
                "AGY_CLI_DISABLE_AUTO_UPDATE": "1", "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1"}
            try:
                command = isolated(pool.binary, arguments, ["--bind", str(home), HOME], await proxy.start())
                process = await asyncio.create_subprocess_exec(
                    *command, env=environment(extra, True), stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL)
                try:
                    said, _ = await asyncio.wait_for(process.communicate(), PROBE_TIMEOUT_S)
                finally:
                    if process.returncode is None:
                        with contextlib.suppress(ProcessLookupError):
                            process.kill()
                        await process.wait()
            finally:
                await proxy.aclose()
        return process.returncode, said.decode(errors="replace")

    def lost_login(self, pool: Pool) -> None:
        """The program says that nobody is signed in: no pool of this login gets work for a while."""
        self.signed_out[pool.cred_dir] = time.monotonic() + SIGNED_OUT_S
        for sibling in self.governor.policy.pools.values():
            if sibling.cred_dir == pool.cred_dir:
                self.governor.forget(sibling.id)

    def build(self, grant: Grant) -> Any:
        pool = grant.pool
        if pool.cloud:
            claude = pool.adapter == "claude_cli"
            return LoginModel(KINDS[pool.adapter], grant.model, token=self.config.claude_token if claude else None,
                              login=pool.cred_dir, program=pool.binary, hosts=HOSTS[pool.adapter], subscription_only=True)
        client = TracedClient(forward=False, follow_redirects=False, transport=httpx.AsyncHTTPTransport(uds=pool.unix_socket))
        return OpenAIChatModel(grant.model, None, base_url="http://localhost/v1", max_tokens_field="max_tokens", client=client,
                               limits=Limits(read_s=900.0))

    @contextlib.asynccontextmanager
    async def slot(self, pool: Pool) -> AsyncIterator[None]:
        """The host has memory for one heavy solver at a time, and the local model is one."""
        if not pool.heavy_flock:
            yield
            return
        try:
            handle = os.open(self.config.heavy_lock, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o660)
        except OSError:
            raise ProviderError("heavy_lock_unavailable") from None
        try:
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(LOCK_POLL_S)
            yield
        finally:
            os.close(handle)

    def model_for(self, request: ExecutionRequest, otherwise: Callable[[ExecutionRequest], Model | None]) -> Model | None:
        """The governed model of a run, or ``otherwise`` for one that names a provider or a class of its own.

        Raises ``RoutingError("CUSTODY_EGRESS_DENIED")`` before anything is started."""
        options, policy = harness_options(request), self.governor.policy
        enclave = options.get("enclave", policy.default_enclave)
        if options.get("custody_class") in RESTRICTED_CUSTODY_CLASSES and enclave in (None, CLOUD_ENCLAVE):
            enclave = options["custody_class"]  # the stricter of the two holds
        task_class, pool = options.get("task_class", self.config.default_task_class), options.get("pool")
        if not all(value is None or isinstance(value, str) for value in (enclave, task_class, pool)):
            raise RoutingError("invalid_quota_options")
        try:
            grants = GrantView.from_json(request.authority_json)
        except ValueError:
            raise RoutingError("invalid_authority_view") from None
        red = enclave is not None and enclave != CLOUD_ENCLAVE
        if red and ("model" in options or grants.reaches_network()):
            raise RoutingError(CustodyEgressDenied.code)
        if not red and pool is None and ("model" in options or task_class not in policy.waterfalls):
            chosen, default = otherwise(request), self.config.default_task_class
            if chosen is not None or "model" in options or default is None:
                return chosen
            task_class = default  # a class that nothing else serves
        said = request.spec.metadata.get(HOST_METADATA)
        override = said.get("override") if isinstance(said, dict) else None
        # The policy file says which pools there are for whom. Grants that name providers narrow that, and never widen it.
        named = any(scope != "*" for scope in grants.provider_scopes())
        granted = frozenset(name for name in policy.pools if grants.allows_provider(name)) if named else None
        run = PoolModel(self, task_class or "", enclave, override, pool, granted)
        try:
            self.governor.admit(run.task_class, enclave, override=override, pool=pool, granted=granted)
        except (CustodyEgressDenied, QuotaUnavailable) as exc:
            raise RoutingError(exc.code) from None
        return run

    def governed(self, otherwise: Callable[[ExecutionRequest], Model | None]) -> Callable[[ExecutionRequest], Model | None]:
        return lambda request: self.model_for(request, otherwise)

    def close(self) -> None:
        self.governor.ledger.close()


class PoolModel:
    """A model whose pool can change between turns, always between and never within one."""

    def __init__(self, pools: SubscriptionPools, task_class: str, enclave: str | None, override: str | None, pool: str | None,
                 granted: Collection[str] | None = None):
        self.pools, self.task_class, self.enclave, self.override, self.pool = pools, task_class, enclave, override, pool
        self.granted = granted
        self.guard = PrefixGuard()
        self.grant: Grant | None = None
        self.inner: Any = None
        self.spilled = False
        self.served: dict[str, Any] = {}

    @property
    def label(self) -> str:
        return "quota/unrouted" if self.grant is None else f"{self.grant.pool.id}/{self.grant.model}"

    @property
    def quota_attributes(self) -> dict[str, Any]:
        """Of the last turn, for its span: names and numbers."""
        return dict(self.served)

    def prime(self, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]]) -> str:
        self.guard.check({"system": system, "tools": tools}, list(messages))
        assert self.guard.prefix_sha256 is not None
        return self.guard.prefix_sha256

    async def _choose(self) -> Grant:
        governor = self.pools.governor
        if self.grant is not None:
            if await governor.holds(self.grant, override=self.override):
                return self.grant  # a warm program is worth more than a fuller pool
            await self._leave()
        try:
            found = await governor.route(self.task_class, self.enclave, override=self.override, pool=self.pool,
                                         granted=self.granted)
        except (CustodyEgressDenied, QuotaUnavailable) as exc:
            raise ProviderError(exc.code) from None
        if isinstance(found, Parked):
            self.pools.changed.set()
            raise QuotaParked(found.wake_at, found.pool, found.window)
        self.grant, self.inner = found, self.pools.build(found)
        self.spilled = self.spilled or found.spillover
        return found

    async def _leave(self) -> None:
        inner, self.inner, self.grant = self.inner, None, None
        if inner is not None and hasattr(inner, "aclose"):
            await inner.aclose()

    async def complete(self, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]]) -> ModelTurn:
        self.guard.check({"system": system, "tools": tools}, list(messages))
        governor = self.pools.governor
        while True:  # each round without an answer takes a pool out, so this ends
            grant = await self._choose()
            try:
                async with self.pools.slot(grant.pool):
                    turn: ModelTurn = await self.inner.complete(system, tools, messages)
            except ProviderError as exc:
                if grant.pool.cloud and needs_login(exc):
                    self.pools.lost_login(grant.pool)
                elif grant.pool.cloud and used_up(grant.pool, exc):
                    governor.exhausted(grant.pool, str(exc), self.inner.reset_at)
                else:
                    raise
                await self._leave()
                self.pools.changed.set()
                continue
            if grant.pool.cloud:
                governor.ledger.record(grant.pool.id, grant.model, input_tokens=turn.usage.get("input_tokens", 0),
                                       output_tokens=turn.usage.get("output_tokens", 0),
                                       cache_read_tokens=turn.usage.get("cache_read_input_tokens", 0))
            left = grant.headroom
            self.served = {"aristoteles.quota.pool_id": grant.pool.id, "aristoteles.quota.model_id": grant.model,
                           "aristoteles.quota.spillover_triggered": self.spilled}
            if left is not None:
                for name, value in (("5h", left.remaining_5h), ("weekly", left.remaining_weekly)):
                    if value is not None:
                        self.served[f"aristoteles.quota.remaining_{name}_pct"] = float(value)
            return turn

    async def aclose(self) -> None:
        grant = self.grant
        await self._leave()
        if grant is not None and grant.pool.cloud:
            self.pools.governor.forget(grant.pool.id)
            self.pools.changed.set()


_SIGNED_OUT = re.compile(r"not (?:logged|signed) in|run /login|please (?:sign|log) in|failed to authenticate", re.IGNORECASE)


def used_up(pool: Pool, exc: ProviderError) -> bool:
    """Whether a program ended because of a limit of its subscription. Antigravity also ends with 3 for that."""
    return exc.code == OVERAGE or limit_reached(str(exc)) or (pool.adapter == "agy_cli" and exc.code == "provider_program_ended:3")


def needs_login(exc: ProviderError) -> bool:
    """Whether a program ended because nobody is signed in, or because the login has expired."""
    return exc.code == "provider_not_signed_in" or (exc.code.startswith("provider_program_error") and _SIGNED_OUT.search(str(exc)) is not None)


def check(config: QuotaConfig, providers: Collection[str] = ()) -> list[str]:
    """What is missing on this host, for ``praxis-harness check``."""
    policy = RouterPolicy.load(config.policy)
    problems = [f"quota pool {name} has the name of a provider" for name in sorted(set(policy.pools) & set(providers))]
    missing = []
    cloud = [pool for pool in policy.pools.values() if pool.cloud]
    for pool in cloud:
        if not Path(pool.binary).is_file():
            problems.append(f"quota pool {pool.id}: no program at {pool.binary}")
        if not (pool.adapter == "claude_cli" and config.claude_token) and not Path(pool.cred_dir).is_dir():
            missing.append(f"quota pool {pool.id}: nobody has signed in at {pool.cred_dir}")
    # One login is enough to work with: a worker must not stop because another is missing.
    return problems + (missing if len(missing) == len(cloud) else [])
