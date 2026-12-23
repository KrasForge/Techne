"""What a worker in a cluster needs: drain on SIGTERM, renewed certificates, identity from the environment."""

import asyncio
import os
import shutil
import signal
import ssl
import subprocess
import sys
import time

import pytest
import uvicorn
from praxis.executors.outcomes import OutcomeStatus
from praxis.transport.http import TransportError

from praxis_harness.cli import check, load_config
from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall
from praxis_harness.tls import ClientTLS, RegistryTransport, follow_server_certificate

from conftest import requires_bwrap
from test_worker import harness, kernel_side, registry


def sleeper(seconds, turns=1):
    call = ToolCall("1", "workspace_exec", {"argv": ["sleep", str(seconds)]})
    return ScriptedModel([ModelTurn(tool_calls=(call,)) for _ in range(turns)] + [ModelTurn(text="done")])


async def started(worker, adapter, request):
    assert (await adapter.start(request)).applied
    while not (worker.executor.sandboxes.get("a") and worker.executor.sandboxes["a"].running):
        await asyncio.sleep(0.01)


@requires_bwrap
def test_drain_finishes_the_run_hands_it_over_and_keeps_the_fence(tmp_path):
    _, heartbeats, transport = registry(tmp_path)
    worker = harness(tmp_path, transport, lambda request: sleeper(0.5))

    async def go():
        registered = await worker.register()
        await worker.heartbeat()
        worker.start_heartbeats()
        adapter, request, _ = kernel_side(tmp_path, registered, worker.app())
        await started(worker, adapter, request)
        drain = asyncio.create_task(worker.drain(10))
        await asyncio.sleep(0.2)
        assert "harness-1" not in heartbeats.available()                        # no new work
        assert "harness-1" in heartbeats.available(include_saturated=True)      # still alive
        await asyncio.sleep(0.6)
        assert not drain.done()             # the run is over, but the kernel has not read the result yet
        outcome = await adapter.collect_result("a")
        await asyncio.sleep(0.3)
        assert not drain.done()             # the kernel is still verifying
        await adapter.report_verdict("a", True)
        handed_over = await asyncio.wait_for(drain, 2)
        assert worker.metrics.values()["techne_verified_commits_total"] == 1
        revoked = worker.fence.revoked
        await worker.stop()
        return outcome, handed_over, revoked
    outcome, handed_over, revoked = asyncio.run(go())
    assert outcome.status == OutcomeStatus.COMPLETED
    assert handed_over and not revoked


@requires_bwrap
def test_a_run_longer_than_the_window_is_paused_with_a_checkpoint(tmp_path):
    _, _, transport = registry(tmp_path)
    worker = harness(tmp_path, transport, lambda request: sleeper(0.4, turns=20))

    async def go():
        registered = await worker.register()
        await worker.heartbeat()
        adapter, request, _ = kernel_side(tmp_path, registered, worker.app())
        await started(worker, adapter, request)
        collect = asyncio.create_task(adapter.collect_result("a"))
        handed_over = await worker.drain(0.1)
        return handed_over, await collect, worker.executor.checkpoints.load("p")
    handed_over, outcome, checkpoint = asyncio.run(go())
    assert handed_over
    assert (outcome.status, outcome.reason) == (OutcomeStatus.PARTIAL, "harness_paused")
    assert checkpoint is not None


def config(tmp_path, extra="", server=""):
    path = tmp_path / "worker.toml"
    path.write_text(f'data_dir = "{tmp_path / "data"}"\nregistry_url = "https://127.0.0.1:1"\n'
                    'registry_token_env = "REG"\nkernel_token_env = "KER"\n' + extra + "\n[server]\n" + server)
    return path


def test_worker_id_from_the_environment(tmp_path):
    env = {"REG": "r", "KER": "k", "POD": "techne-worker-3"}
    assert load_config(config(tmp_path, 'worker_id_env = "POD"'), env).worker_id == "techne-worker-3"
    for bad in ('worker_id_env = "UNSET"', 'worker_id_env = "POD"\nworker_id = "x"'):
        with pytest.raises(ValueError):
            load_config(config(tmp_path, bad), env)
    loaded = load_config(config(tmp_path, 'worker_id = "x"\nregistry_ca_file = "/missing/ca.pem"'), env)
    assert "missing file: /missing/ca.pem" in check(loaded)


@pytest.fixture
def pki(tmp_path):
    if shutil.which("openssl") is None:
        pytest.skip("openssl required")

    def run(*args):
        subprocess.run(["openssl", *args], check=True, capture_output=True, cwd=tmp_path)

    def issue(name):
        run("req", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{name}.new", "-out", f"{name}.csr", "-subj", f"/CN={name}")
        run("x509", "-req", "-in", f"{name}.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial",
            "-extfile", "leaf.ext", "-out", f"{name}.crtnew", "-days", "1")
        os.replace(tmp_path / f"{name}.new", tmp_path / f"{name}.key")
        os.replace(tmp_path / f"{name}.crtnew", tmp_path / f"{name}.crt")
    run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.crt", "-subj", "/CN=ca", "-days", "1",
        "-addext", "keyUsage=critical,keyCertSign")
    # Python 3.13 verifies strictly: a leaf without an authority key identifier is refused.
    (tmp_path / "leaf.ext").write_text("subjectAltName=IP:127.0.0.1\nauthorityKeyIdentifier=keyid\n")
    issue("server")
    issue("client")
    return tmp_path, issue


def test_mutual_tls_to_the_registry_and_a_renewed_certificate(pki):
    root, issue = pki
    ca, cert, key = (str(root / n) for n in ("ca.crt", "server.crt", "server.key"))

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b'{"ok": true}'})

    def serial(port):
        pem = ssl.get_server_certificate(("127.0.0.1", port))
        return subprocess.run(["openssl", "x509", "-noout", "-serial"], input=pem, capture_output=True, text=True).stdout

    async def go():
        settings = uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off", ssl_certfile=cert, ssl_keyfile=key,
                                  ssl_ca_certs=ca, ssl_cert_reqs=ssl.CERT_REQUIRED, log_level="error")
        settings.load()
        server = uvicorn.Server(settings)
        serving = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        follower = asyncio.create_task(follow_server_certificate(settings.ssl, cert, key, 0.05))
        url = f"https://127.0.0.1:{port}"
        good = RegistryTransport(url, "t", ClientTLS(ca, str(root / "client.crt"), str(root / "client.key")))
        assert await good.request("GET", "/") == {"ok": True}
        with pytest.raises(TransportError):
            await RegistryTransport(url, "t", ClientTLS(ca, None, None)).request("GET", "/")
        before = good.tls.context()
        assert good.tls.context() is before
        first = await asyncio.to_thread(serial, port)
        issue("server")
        issue("client")
        await asyncio.sleep(0.3)
        assert await good.request("GET", "/") == {"ok": True} and good.tls.context() is not before
        second = await asyncio.to_thread(serial, port)
        follower.cancel()
        server.should_exit = True
        await serving
        return first, second
    first, second = asyncio.run(go())
    assert first and second and first != second


@requires_bwrap
def test_sigterm_ends_an_idle_worker_with_success(tmp_path):
    """The real process: registers with a real registry over HTTP, drains on SIGTERM, exits 0."""
    port_file = tmp_path / "port"
    code = f"""
import asyncio, sys, uvicorn
sys.path.insert(0, {os.path.dirname(__file__)!r})
from praxis.remote.asgi import WorkerApplication
from praxis.remote.heartbeat import Heartbeats, RegistryRPC
from praxis.remote.workers import WorkerRegistry
from praxis.storage.sqlite import SQLiteStore
store = SQLiteStore({str(tmp_path / 'kernel.db')!r})
app = WorkerApplication(RegistryRPC(Heartbeats(WorkerRegistry(store, lambda c, w: "o" if c == "Bearer r" else None))))
async def main():
    server = uvicorn.Server(uvicorn.Config(app, port=0, lifespan="off", log_level="error"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(.01)
    open({str(port_file)!r} + ".tmp", "w").write(str(server.servers[0].sockets[0].getsockname()[1]))
    import os; os.replace({str(port_file)!r} + ".tmp", {str(port_file)!r})
    await task
asyncio.run(main())
"""
    kernel = subprocess.Popen([sys.executable, "-c", code])
    try:
        for _ in range(500):
            if port_file.exists():
                break
            time.sleep(0.02)
        path = tmp_path / "worker.toml"
        path.write_text(f'worker_id = "w"\ndata_dir = "{tmp_path / "data"}"\nregistry_url = "http://127.0.0.1:{port_file.read_text()}"\n'
                        'registry_token_env = "REG"\nkernel_token_env = "KER"\n[server]\nport = 0\n')
        worker = subprocess.Popen([sys.executable, "-c", "import sys; from praxis_harness.cli import main; sys.exit(main())",
                                   "serve", "--config", str(path)],
                                  env={**os.environ, "REG": "r", "KER": "k"}, stderr=subprocess.PIPE, text=True)
        for line in worker.stderr:
            if "Uvicorn running" in line:
                break
        worker.send_signal(signal.SIGTERM)
        rest = worker.stderr.read()
        assert worker.wait(20) == 0, rest
        assert "drained" in rest and "fence lost" not in rest
    finally:
        kernel.terminate()
        kernel.wait(10)


def test_a_connector_uses_its_private_ca_and_client_certificate(pki, tmp_path):
    from mcp.server.fastmcp import FastMCP

    from praxis_harness.authority import GrantView
    from praxis_harness.bridge import Bridge, Connector
    from praxis_harness.fence import Fence

    root, _ = pki
    server = FastMCP("remote", stateless_http=True)

    @server.tool()
    def double(number: int) -> dict:
        return {"result": number * 2}

    grants = GrantView(({"resource": "executor", "actions": ["execute"], "scope": "mcp:remote"},))

    async def invoke(url, **tls):
        bridge = Bridge({"remote": Connector("remote", "http", url=url, **tls)}, grants, Fence(1))
        try:
            return await bridge.invoke("remote", "double", {"number": 21})
        finally:
            await bridge.aclose()

    async def go():
        settings = uvicorn.Config(server.streamable_http_app(), host="127.0.0.1", port=0, log_level="error",
                                  ssl_certfile=str(root / "server.crt"), ssl_keyfile=str(root / "server.key"),
                                  ssl_ca_certs=str(root / "ca.crt"), ssl_cert_reqs=ssl.CERT_REQUIRED)
        running = uvicorn.Server(settings)
        task = asyncio.create_task(running.serve())
        while not running.started:
            await asyncio.sleep(0.01)
        url = f"https://127.0.0.1:{running.servers[0].sockets[0].getsockname()[1]}/mcp"
        ca = {"ca_file": str(root / "ca.crt")}
        answer = await invoke(url, **ca, client_certfile=str(root / "client.crt"), client_keyfile=str(root / "client.key"))
        assert answer["result"] == 42
        with pytest.raises(BaseException):  # an exception group of the transport's task group
            await invoke(url, **ca)
        running.should_exit = True
        await task
    asyncio.run(asyncio.wait_for(go(), 30))
    with pytest.raises(ValueError):
        Connector("remote", "http", url="http://remote", ca_file="/ca.pem")
