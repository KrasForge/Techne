"""``praxis-harness {check,serve} --config worker.toml``."""

import argparse
import asyncio
import os
import shutil
import signal
import ssl
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Any

from praxis.observability import spans
from praxis.transport.http import TransportError

from praxis_harness.bridge import Connector
from praxis_harness.executor import MAX_TURNS
from praxis_harness.github import GitHub, parse_github
from praxis_harness.limits import Limits
from praxis_harness.metrics import OTLPExporter
from praxis_harness.playbooks import PlaybookEntry, PlaybookError, PlaybookLibrary
from praxis_harness.profiles import ProfileError, ProfileLibrary
from praxis_harness.providers.registry import ProviderConfig, model_factory
from praxis_harness.repositories import Repositories
from praxis_harness.repositories import parse as parse_repositories
from praxis_harness.routing import Price, Route, RouteTable
from praxis_harness.sandbox import Sandbox
from praxis_harness.scrub import SecretScrubber
from praxis_harness.secrets import EnvironmentSecrets
from praxis_harness.tls import ClientTLS, RegistryTransport, follow_server_certificate
from praxis_harness.worker import MOVED, HarnessWorker

if TYPE_CHECKING:
    from praxis_harness.quota import QuotaConfig


@dataclass(frozen=True)
class WorkerConfig:
    worker_id: str
    data_dir: Path
    registry_url: str
    registry_token: str
    kernel_token: str
    host: str = "127.0.0.1"
    port: int = 8710
    capacity: int = 1
    locality: str = ""
    heartbeat_seconds: float = 5.0
    lease_seconds: float = 30.0
    drain_seconds: float = 90.0
    registry_ca_file: str | None = None
    registry_client_certfile: str | None = None
    registry_client_keyfile: str | None = None
    tls_certfile: str | None = None
    tls_keyfile: str | None = None
    tls_client_ca: str | None = None
    default_model: str | None = None
    providers: tuple[ProviderConfig, ...] = ()
    connectors: tuple[Connector, ...] = ()
    secret_bindings: tuple[tuple[str, str], ...] = ()
    secret_sources: tuple[tuple[str, str], ...] = ()
    playbooks: tuple[PlaybookEntry, ...] = ()
    routes: tuple[tuple[str, Route], ...] = ()
    prices: tuple[tuple[str, Price], ...] = ()
    secret_hosts: tuple[tuple[str, tuple[str, ...]], ...] = ()
    limits: Limits = Limits()
    profiles_dir: Path | None = None
    catalogue_token: str | None = None
    quota: "QuotaConfig | None" = None
    repositories: Repositories | None = None
    granted_scopes: tuple[str, ...] | None = None
    public_network: bool = False
    github: GitHub | None = None
    max_turns: int = MAX_TURNS
    isolated_tools: tuple[str, ...] = ()

    def scrubber(self) -> SecretScrubber:
        """Knows every credential of this worker, so none of them can reach a transcript or a log."""
        return SecretScrubber(s for s in (self.registry_token, self.kernel_token, self.catalogue_token,
                                          self.quota.claude_token if self.quota else None, *(p.api_key for p in self.providers),
                                          *(c.bearer for c in self.connectors)) if s)


def quota_config(raw: Any, env: dict[str, str]) -> "QuotaConfig | None":
    if raw is None:
        return None
    from praxis_harness.quota import QuotaConfig  # needs a Praxis with praxis.quota, which only this section asks for

    if not isinstance(raw, dict) or set(raw) - {"policy", "default_task_class", "claude_token_env", "heavy_lock"} \
            or not all(isinstance(v, str) for v in raw.values()) or "policy" not in raw:
        raise ValueError("quota supports only policy (required), default_task_class, claude_token_env and heavy_lock")
    token_env = raw.get("claude_token_env")
    if token_env is not None and not env.get(token_env):
        raise ValueError("quota.claude_token_env names an unset variable")
    return QuotaConfig(Path(raw["policy"]), raw.get("default_task_class"), env[token_env] if token_env else None,
                       **({"heavy_lock": Path(raw["heavy_lock"])} if "heavy_lock" in raw else {}))


def load_config(path: Path, environ: dict[str, str] | None = None, *, standalone: bool = False) -> WorkerConfig:
    """``standalone`` is for ``techne run``: no kernel, so no tokens, registry or data directory."""
    env = dict(os.environ) if environ is None else environ
    raw: dict[str, Any] = tomllib.loads(path.read_text())
    server = raw.pop("server", {})
    providers = []
    for name, entry in raw.pop("providers", {}).items():
        entry = dict(entry)
        key_env = entry.pop("api_key_env", None)
        if key_env is not None and not env.get(key_env):
            raise ValueError(f"providers.{name}.api_key_env names an unset variable")
        providers.append(ProviderConfig(name, api_key=env.get(key_env) if key_env else None, **entry))
    secrets: dict[str, Any] = {}
    for name in ("registry_token", "kernel_token"):
        variable = raw.pop(f"{name}_env", None)
        if standalone:
            secrets[name] = env.get(str(variable), "")
            continue
        if not isinstance(variable, str) or not env.get(variable):
            raise ValueError(f"{name}_env must name a set environment variable")
        secrets[name] = env[variable]
    catalogue_env = raw.pop("catalogue_token_env", None)
    if catalogue_env is not None and not standalone and not env.get(catalogue_env):
        raise ValueError("catalogue_token_env must name a set environment variable")
    catalogue_token = env.get(catalogue_env) if catalogue_env else None
    connectors = []
    for name, entry in raw.pop("mcp", {}).items():
        entry = dict(entry)
        bearer_env = entry.pop("bearer_env", None)
        if bearer_env is not None and not env.get(bearer_env):
            raise ValueError(f"mcp.{name}.bearer_env names an unset variable")
        command = tuple(entry.pop("command", ()))
        connectors.append(Connector(name, bearer=env.get(bearer_env) if bearer_env else None, command=command, **entry))
    playbooks = tuple(PlaybookEntry(name, Path(entry["path"]), entry["sha256"], str(entry.get("version", "1")))
                      for name, entry in raw.pop("playbooks", {}).items())
    routes = tuple((task, Route(tuple(entry.get("models", ())), tuple(entry.get("subagent_models", ()))))
                   for task, entry in raw.pop("routing", {}).items())
    prices = tuple((label, Price(**entry)) for label, entry in raw.pop("prices", {}).items())
    provider_names = {p.name for p in providers}
    for task, route in routes:
        missing = {m.split("/", 1)[0] for m in route.models + route.subagent_models} - provider_names
        if missing:
            raise ValueError(f"routing.{task} names unconfigured providers: {sorted(missing)}")
    secrets_section = raw.pop("secrets", {})
    bindings = dict(secrets_section.get("bindings", {}))
    sources = dict(secrets_section.get("sources", {}))
    hosts = {name: tuple(found) if isinstance(found, list) else () for name, found in
             dict(secrets_section.get("hosts", {})).items()}
    if set(secrets_section) - {"bindings", "sources", "hosts", "optional"}:
        raise ValueError("secrets supports only bindings, sources, hosts and optional")
    missing_secrets = {name for name in secrets_section.get("optional", []) if name in sources and not env.get(sources[name])}
    github_section = raw.pop("github", None)
    if isinstance(github_section, dict) and github_section.get("secret") in missing_secrets:
        github_section = None  # not set up yet: runs go without it
    bindings = {variable: name for variable, name in bindings.items() if name not in missing_secrets}
    github = parse_github(github_section, bindings)
    for name in bindings.values():
        if name not in sources or not env.get(sources[name]):
            raise ValueError(f"secret {name} has no set source variable")
        if not hosts.get(name) or not all(isinstance(h, str) and h.strip("*.") for h in hosts[name]):
            raise ValueError(f'secret {name} needs its hosts: [secrets.hosts] "{name}" = ["api.example.org"]. Commands '
                             "get a handle, and only the egress proxy puts the value into requests to these hosts")
    limits = Limits.parse(raw.pop("limits", None))
    profiles_dir = raw.pop("profiles_dir", None)
    quota = quota_config(raw.pop("quota", None), env)
    granted = raw.pop("granted_scopes", None)
    if granted is not None:
        if not isinstance(granted, list) or not all(isinstance(s, str) and s.count("/") == 1 for s in granted):
            raise ValueError('granted_scopes is a list such as ["noesis/search"]')
        granted = tuple(granted)
    max_turns = raw.pop("max_turns", MAX_TURNS)
    if isinstance(max_turns, bool) or not isinstance(max_turns, int) or not 1 <= max_turns <= 1000:
        raise ValueError("max_turns is a number from 1 to 1000")
    isolated = raw.pop("isolated_tools", [])
    if not isinstance(isolated, list) or not all(isinstance(s, str) for s in isolated) or set(isolated) - {c.name for c in connectors}:
        raise ValueError("isolated_tools is a list of names from [mcp]")
    network = raw.pop("network", None)
    if network not in (None, "public"):
        raise ValueError('network supports only "public"')
    repositories = parse_repositories(raw.pop("repositories", None), Path(raw.get("data_dir", ".")))
    if standalone:
        raw = {"worker_id": "local", "data_dir": ".", "registry_url": "", **raw}
    id_env = raw.pop("worker_id_env", None)
    if id_env is not None:
        if "worker_id" in raw or not env.get(id_env):
            raise ValueError("worker_id_env must name a set environment variable and replaces worker_id")
        raw["worker_id"] = env[id_env]
    unknown = set(raw) - {"drain_seconds", "registry_ca_file", "registry_client_certfile", "registry_client_keyfile",
                          "worker_id", "data_dir", "registry_url", "capacity", "locality",
                          "heartbeat_seconds", "lease_seconds", "default_model"}
    if unknown:
        raise ValueError(f"unknown settings: {sorted(unknown)}")
    return WorkerConfig(data_dir=Path(raw.pop("data_dir")), **raw, **secrets, providers=tuple(providers), connectors=tuple(connectors),
                        secret_bindings=tuple(sorted(bindings.items())), secret_sources=tuple(sorted(sources.items())),
                        playbooks=playbooks, routes=routes, prices=prices, secret_hosts=tuple(sorted(hosts.items())),
                        limits=limits, profiles_dir=Path(profiles_dir) if profiles_dir else None,
                        catalogue_token=catalogue_token, quota=quota, repositories=repositories, granted_scopes=granted, public_network=network == "public", github=github, max_turns=max_turns, isolated_tools=tuple(isolated),
                        **{k: server[k] for k in ("host", "port", "tls_certfile", "tls_keyfile", "tls_client_ca")
                           if k in server})


def check(config: WorkerConfig) -> list[str]:
    problems = []
    try:
        Sandbox(config.data_dir if config.data_dir.is_dir() else Path.cwd()).command(["true"])
    except ValueError as exc:
        problems.append(f"Bubblewrap isolation unavailable: {exc}")
    if (config.tls_certfile is None) != (config.tls_keyfile is None):
        problems.append("tls_certfile and tls_keyfile must be set together")
    if config.tls_client_ca and not config.tls_certfile:
        problems.append("tls_client_ca requires a server certificate")
    if config.host not in ("127.0.0.1", "::1", "localhost") and not config.tls_client_ca:
        problems.append("a non-loopback listener requires mutual TLS (server.tls_client_ca)")
    if (config.registry_client_certfile is None) != (config.registry_client_keyfile is None):
        problems.append("registry_client_certfile and registry_client_keyfile must be set together")
    if registry_tls(config) is not None and not config.registry_url.startswith("https://"):
        problems.append("registry TLS files need an https registry_url")
    files = (*(f for c in config.connectors for f in c.tls_files), config.tls_certfile, config.tls_keyfile, config.tls_client_ca, config.registry_ca_file,
             config.registry_client_certfile, config.registry_client_keyfile)
    problems += [f"missing file: {f}" for f in dict.fromkeys(files) if f and not Path(f).is_file()]
    if config.repositories is not None and shutil.which(config.repositories.git) is None:
        problems.append("repositories: no git in PATH")
    if config.quota is not None:
        from praxis_harness import quota
        try:
            problems += quota.check(config.quota, {p.name for p in config.providers})
        except ValueError as exc:
            problems.append(str(exc))
    try:
        PlaybookLibrary.load(config.playbooks)
        ProfileLibrary.load(config.profiles_dir)
    except (PlaybookError, ProfileError) as exc:
        problems.append(str(exc))
    return problems


def registry_tls(config: WorkerConfig) -> ClientTLS | None:
    files = (config.registry_ca_file, config.registry_client_certfile, config.registry_client_keyfile)
    return ClientTLS(*files) if any(files) else None


async def serve(config: WorkerConfig) -> int:
    """Serve until a signal has drained the worker (0) or its fence is lost (1: restart to register again)."""
    import uvicorn

    registry = RegistryTransport(config.registry_url, config.registry_token, registry_tls(config))
    models = model_factory({p.name: p for p in config.providers}, config.default_model,
                           RouteTable(dict(config.routes)) if config.routes else None)
    pools = None
    if config.quota is not None:
        from praxis_harness.quota import SubscriptionPools
        pools = SubscriptionPools(config.quota, config.data_dir)
        models = pools.governed(models)
    worker = HarnessWorker(config.worker_id, config.data_dir, registry, config.kernel_token, models,
                           capacity=config.capacity, locality=config.locality,
                           heartbeat_seconds=config.heartbeat_seconds, lease_seconds=config.lease_seconds,
                           connectors={c.name: c for c in config.connectors},
                           secret_provider=EnvironmentSecrets(dict(config.secret_sources)) if config.secret_sources else None,
                           secret_bindings=dict(config.secret_bindings),
                           playbooks=PlaybookLibrary.load(config.playbooks), prices=dict(config.prices),
                           secret_hosts=dict(config.secret_hosts), scrubber=config.scrubber(), limits=config.limits,
                           profiles=ProfileLibrary.load(config.profiles_dir), catalogue_token=config.catalogue_token,
                           quota=pools, repositories=config.repositories,
                           granted_scopes=config.granted_scopes, public_network=config.public_network,
                           github=config.github, max_turns=config.max_turns, isolated_tools=config.isolated_tools)
    try:
        registered = await worker.register()
    except TransportError as exc:
        print(f"registration failed: {exc.code}" + (f" {exc.status}" if exc.status else ""), file=sys.stderr)
        if exc.status == MOVED:
            print("the host has a port of its own for workers: set registry_url to the one in its [worker_server]", file=sys.stderr)
        return 1
    print(f"registered {registered.worker_id} generation {registered.generation}", file=sys.stderr)
    worker.start_heartbeats()
    settings = uvicorn.Config(worker.app(), host=config.host, port=config.port, lifespan="off", server_header=False,
                              ssl_certfile=config.tls_certfile, ssl_keyfile=config.tls_keyfile,
                              ssl_ca_certs=config.tls_client_ca,
                              ssl_cert_reqs=ssl.CERT_REQUIRED if config.tls_client_ca else ssl.CERT_NONE)
    settings.load()
    spans.configure("techne")
    exporter = OTLPExporter.from_environment(worker.metrics)
    if exporter is not None:
        exporter.start()
    loop = asyncio.get_running_loop()
    drains: list[asyncio.Task[None]] = []

    class Server(uvicorn.Server):
        asked = False

        def handle_exit(self, sig: int, frame: FrameType | None) -> None:
            if self.asked or sig != signal.SIGTERM:
                super().handle_exit(sig, frame)  # Ctrl-C, or a second signal: leave now
                return
            self.asked = True
            loop.call_soon_threadsafe(lambda: drains.append(loop.create_task(drain())))

    async def drain() -> None:
        try:
            print("draining", file=sys.stderr)
            complete = await worker.drain(config.drain_seconds)
            print("drained" if complete else "drain window over with work left", file=sys.stderr)
        finally:
            server.should_exit = True

    server = Server(settings)
    assert worker.fence is not None

    def fenced(reason: str) -> None:
        if reason == "worker_stopped":
            return  # our own stop, after the server ended
        print(f"fence lost: {reason}", file=sys.stderr)
        server.should_exit = True

    # A superseded or expired generation never comes back by itself: end, so a supervisor starts a new one.
    worker.fence.on_revoke(fenced)
    follower = None
    if settings.ssl is not None and config.tls_certfile and config.tls_keyfile:
        follower = asyncio.create_task(follow_server_certificate(settings.ssl, config.tls_certfile, config.tls_keyfile))
    try:
        await server.serve()
        return 1 if worker.fence.revoked else 0
    finally:
        if follower is not None:
            follower.cancel()
        await worker.stop()
        if exporter is not None:
            await exporter.aclose()  # a worker scaled to zero still reports its last run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="praxis-harness")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "serve"):
        commands.add_parser(name).add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except (OSError, ValueError, KeyError, TypeError, tomllib.TOMLDecodeError) as exc:
        print(f"invalid config: {exc}", file=sys.stderr)
        return 2
    problems = check(config)
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        return 1
    if args.command == "check":
        print("ok")
        return 0
    return asyncio.run(serve(config))
