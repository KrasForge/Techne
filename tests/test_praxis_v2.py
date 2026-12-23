"""Praxis v2 end to end: the host has a port of its own for workers, and a graph node brings ``mcp`` grants."""

import asyncio
import hashlib
import sys
from pathlib import Path

import pytest
from praxis.host.app import build_host
from praxis.host.auth import token_digest
from praxis.host.config import parse_host_config
from praxis.transport.http import TransportError

from praxis_harness import cli
from praxis_harness.bridge import Connector
from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall
from praxis_harness.worker import HarnessWorker

from conftest import ASGITransport, requires_bwrap
from test_bridge import FIXTURE, calls

CLIENT, REGISTRATION, DISPATCH = "c" * 48, "r" * 48, "d" * 48
SCOPES = ["noesis-knowledge-engine/search_datasets"]


class Later:
    """The host is built with its workers' transports, before the worker has an app."""

    target: ASGITransport

    async def request(self, *args):
        return await self.target.request(*args)


def host_with_two_ports(tmp_path, worker):
    return build_host(parse_host_config({
        "data_dir": str(tmp_path / "host"), "executors": ["fake"],
        "clients": [{"id": "ops", "token_sha256": token_digest(CLIENT), "roles": ["admin"]}],
        "authority": {"fs_stage_write": ["."], "mcp_scopes": SCOPES},
        "worker_server": {"port": 9444},
        "remote": {"executors": ["harness"], "dispatch_token_env": "DISPATCH",
                   "workers": [{"id": "harness-1", "url": "http://127.0.0.1:8710",
                                "token_sha256": hashlib.sha256(REGISTRATION.encode()).hexdigest()}]},
    }), environ={"DISPATCH": DISPATCH}, remote_transports={"harness-1": worker})


def harness(tmp_path, registry, model=None, **options):
    return HarnessWorker("harness-1", tmp_path / "worker", registry, DISPATCH, lambda request: model,
                         heartbeat_seconds=0.05, lease_seconds=30, **options)


@requires_bwrap
def test_a_graph_node_runs_on_the_worker_with_exactly_its_tools(tmp_path):
    log = tmp_path / "calls.log"
    server = Connector("noesis-knowledge-engine", "stdio", discovery="none",
                       command=(sys.executable, FIXTURE, "server", "noesis-knowledge-engine", str(log)))

    def invoke(number, tool):
        return ToolCall(number, "invoke_capability", {"server": server.name, "tool": tool, "arguments": {"q": "air"}})
    model = ScriptedModel([
        ModelTurn(tool_calls=(invoke("1", "search_datasets"), invoke("2", "big_table"),
                              ToolCall("3", "workspace_fs", {"op": "write", "path": "report.md", "content": "air"}))),
        ModelTurn(text="done")])
    document = {"schema": "praxis.process-graph", "schema_version": 2, "dependencies": [], "nodes": [{
        "node_id": "search", "authority": {"fs_stage_write": ["."], "mcp_scopes": SCOPES},
        "spec": {"objective": "find air datasets", "executor": "harness", "contract": {"required_outputs": ["report.md"]}}}]}

    async def go():
        link = Later()
        host = host_with_two_ports(tmp_path, link)
        worker = harness(tmp_path, ASGITransport(host.worker_app, REGISTRATION), model, connectors={server.name: server})
        await worker.register()
        link.target = ASGITransport(worker.app(), DISPATCH)
        assert await worker.heartbeat()
        admitted = await ASGITransport(host.app, CLIENT).request("POST", "/v1/graphs", document)
        process_id = admitted["nodes"]["search"]
        outcome = await asyncio.wait_for(host.remote.tasks[process_id], 30)
        published = sorted(p.name for p in Path(tmp_path / "host/canonical").rglob("report.md"))
        await worker.stop()
        host.close()
        return outcome, published
    outcome, published = asyncio.run(go())
    assert outcome.status.value == "completed", outcome
    assert "report.md" in published
    assert [call["tool"] for call in calls(log)] == ["search_datasets"]


def test_the_old_port_ends_a_worker_with_the_reason(tmp_path):
    async def go():
        host = host_with_two_ports(tmp_path, Later())
        now = [0.0]
        worker = harness(tmp_path, ASGITransport(host.worker_app, REGISTRATION), clock=lambda: now[0])
        await worker.register()
        worker.registry = ASGITransport(host.app, REGISTRATION)
        with pytest.raises(TransportError) as moved:
            await worker.register()
        assert moved.value.status == 421
        assert await worker.heartbeat()                 # running work keeps the rest of its lease
        now[0] = 31.0
        assert not await worker.heartbeat()
        host.close()
        return worker.fence.reason
    assert asyncio.run(go()) == "worker_api_moved"


def test_serve_says_which_setting_to_change(tmp_path, monkeypatch, capsys):
    host = host_with_two_ports(tmp_path, Later())
    monkeypatch.setattr(cli, "RegistryTransport", lambda *args: ASGITransport(host.app, REGISTRATION))
    monkeypatch.setenv("REG", REGISTRATION)
    monkeypatch.setenv("KER", DISPATCH)
    path = tmp_path / "worker.toml"
    path.write_text(f'worker_id = "harness-1"\ndata_dir = "{tmp_path / "data"}"\nregistry_url = "http://127.0.0.1:8443"\n'
                    'registry_token_env = "REG"\nkernel_token_env = "KER"\n')
    assert cli.main(["serve", "--config", str(path)]) == 1
    printed = capsys.readouterr().err
    assert "421" in printed and "registry_url" in printed
    host.close()
