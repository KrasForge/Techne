"""A host-scoped network grant opens exactly those hosts, through the proxy and nothing else."""

import asyncio
import json
import sys

from praxis_harness.authority import GrantView
from praxis_harness.egress import RELAY_PORT, EgressProxy
from praxis_harness.sandbox import Sandbox

from conftest import requires_bwrap

pytestmark = requires_bwrap

# What a command does with HTTPS_PROXY, without TLS: CONNECT, then talk to the peer.
CLIENT = f"""
import os, socket, sys
assert "BEGIN CERTIFICATE" in open(os.environ["SSL_CERT_FILE"]).read()
assert os.environ["HTTPS_PROXY"] == "http://127.0.0.1:{RELAY_PORT}"
s = socket.create_connection(("127.0.0.1", {RELAY_PORT}))
s.sendall(f"CONNECT {{sys.argv[1]}} HTTP/1.1\\r\\nHost: x\\r\\n\\r\\n".encode())
reply = s.recv(4096).decode()
print(reply.split("\\r\\n")[0])
if " 200 " in reply:
    s.sendall(b"ping")
    print(s.recv(100).decode())
else:
    print(reply.rsplit("\\r\\n", 1)[1].strip())
"""


def grants(*scopes):
    return GrantView.from_json(json.dumps([{"resource": "network", "actions": ["connect"], "scope": s} for s in scopes]))


def test_grants_choose_between_proxy_whole_network_and_nothing():
    assert (grants().names_hosts(), grants().allows_network()) == (False, False)
    assert (grants("*").names_hosts(), grants("*").allows_network()) == (False, True)
    view = grants("api.example.org", "*.data.example")
    assert view.names_hosts() and not view.allows_network()
    assert view.allows_host("api.example.org") and view.allows_host("eu.data.example")
    assert not any(view.allows_host(h) for h in ("example.org", "api.example.org.evil.test", "data.example", "", "a b"))


def test_only_the_granted_host_and_port_are_reachable(tmp_path):
    async def go():
        async def echo(reader, writer):
            writer.write(b"pong:" + await reader.read(100))
            await writer.drain()
            writer.close()
        server = await asyncio.start_server(echo, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        proxy = EgressProxy(grants("localhost").allows_host, frozenset({port}))
        box = Sandbox(tmp_path, egress=proxy)

        async def ask(target):
            result = await box.run([sys.executable, "-c", CLIENT, target])
            assert result.exit_code == 0, result.stderr
            return result.stdout.splitlines()
        granted = await ask(f"localhost:{port}")
        host = await ask(f"127.0.0.1:{port}")
        other_port = await ask("localhost:22")
        direct = await box.run([sys.executable, "-c",
                                f"import socket; socket.create_connection(('127.0.0.1', {port}), 2)"])
        failing = await box.run(["sh", "-c", "exit 7"])
        directory = proxy.directory
        await box.aclose()
        server.close()
        return granted, host, other_port, direct, failing, directory, proxy.refused, port
    granted, host, other_port, direct, failing, directory, refused, port = asyncio.run(go())
    assert granted == ["HTTP/1.1 200 Connection established", "pong:ping"]
    assert host == other_port == ["HTTP/1.1 403 EgressForbidden", '{"error": "EgressForbidden", "reason": "egress_not_granted"}']
    assert refused == [f"127.0.0.1:{port}", "localhost:22"]
    assert direct.exit_code != 0 and "refused" in direct.stderr.lower()   # the namespace itself has no way out
    assert failing.exit_code == 7                                         # the relay keeps the command's exit code
    assert not directory.exists()
