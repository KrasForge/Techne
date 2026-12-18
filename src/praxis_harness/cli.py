"""``praxis-harness {check,serve} --config worker.toml``."""

import argparse
import asyncio
import os
import ssl
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from praxis.transport.http import HTTPTransport

from praxis_harness.bridge import Connector
from praxis_harness.playbooks import PlaybookEntry, PlaybookError, PlaybookLibrary
from praxis_harness.providers.registry import ProviderConfig, model_factory
from praxis_harness.routing import Price, Route, RouteTable
from praxis_harness.sandbox import Sandbox
from praxis_harness.secrets import EnvironmentSecrets
from praxis_harness.worker import HarnessWorker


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


def load_config(path: Path, environ: dict[str, str] | None = None) -> WorkerConfig:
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
        if not isinstance(variable, str) or not env.get(variable):
            raise ValueError(f"{name}_env must name a set environment variable")
        secrets[name] = env[variable]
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
    if set(secrets_section) - {"bindings", "sources"}:
        raise ValueError("secrets supports only bindings and sources")
    for name in bindings.values():
        if name not in sources or not env.get(sources[name]):
            raise ValueError(f"secret {name} has no set source variable")
    unknown = set(raw) - {"worker_id", "data_dir", "registry_url", "capacity", "locality",
                          "heartbeat_seconds", "lease_seconds", "default_model"}
    if unknown:
        raise ValueError(f"unknown settings: {sorted(unknown)}")
    return WorkerConfig(data_dir=Path(raw.pop("data_dir")), **raw, **secrets, providers=tuple(providers), connectors=tuple(connectors),
                        secret_bindings=tuple(sorted(bindings.items())), secret_sources=tuple(sorted(sources.items())),
                        playbooks=playbooks, routes=routes, prices=prices,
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
    try:
        PlaybookLibrary.load(config.playbooks)
    except PlaybookError as exc:
        problems.append(str(exc))
    return problems


async def serve(config: WorkerConfig) -> None:
    import uvicorn

    registry = HTTPTransport(config.registry_url, headers={"Authorization": f"Bearer {config.registry_token}"})
    models = model_factory({p.name: p for p in config.providers}, config.default_model,
                           RouteTable(dict(config.routes)) if config.routes else None)
    worker = HarnessWorker(config.worker_id, config.data_dir, registry, config.kernel_token, models,
                           capacity=config.capacity, locality=config.locality,
                           heartbeat_seconds=config.heartbeat_seconds, lease_seconds=config.lease_seconds,
                           connectors={c.name: c for c in config.connectors},
                           secret_provider=EnvironmentSecrets(dict(config.secret_sources)) if config.secret_sources else None,
                           secret_bindings=dict(config.secret_bindings),
                           playbooks=PlaybookLibrary.load(config.playbooks), prices=dict(config.prices))
    registered = await worker.register()
    print(f"registered {registered.worker_id} generation {registered.generation}", file=sys.stderr)
    worker.start_heartbeats()
    settings = uvicorn.Config(worker.app(), host=config.host, port=config.port, lifespan="off", server_header=False,
                              ssl_certfile=config.tls_certfile, ssl_keyfile=config.tls_keyfile,
                              ssl_ca_certs=config.tls_client_ca,
                              ssl_cert_reqs=ssl.CERT_REQUIRED if config.tls_client_ca else ssl.CERT_NONE)
    try:
        await uvicorn.Server(settings).serve()
    finally:
        await worker.stop()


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
    asyncio.run(serve(config))
    return 0
