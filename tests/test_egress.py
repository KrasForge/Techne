"""A host-scoped network grant opens exactly those hosts, through the proxy and nothing else."""

import asyncio
import json
import socket
import sys

from praxis_harness.authority import GrantView
from praxis_harness import egress
from praxis_harness.egress import RELAY_PORT, EgressProxy, connect_public, is_public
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


def test_public_addresses_and_their_disguises():
    assert all(map(is_public, ("140.82.121.4", "2606:50c0:8000::153", "64:ff9b::8c52:7904")))
    for address in ("127.0.0.1", "10.0.0.1", "192.168.1.1", "172.16.0.1", "100.64.0.1", "169.254.169.254", "0.0.0.0", "224.0.0.1",
                    "255.255.255.255", "::1", "::", "fe80::1%eth0", "fd00::1", "::ffff:127.0.0.1", "64:ff9b::7f00:1", "2002:7f00:1::"):
        assert not is_public(address), address


def test_the_public_network_is_not_that_of_this_machine(tmp_path, monkeypatch):
    names = {"inside.test": ["127.0.0.1"], "mixed.test": ["140.82.121.4", "10.0.0.1"], "own.test": ["127.0.0.1"], "far.test": ["127.0.0.1"]}

    async def go():
        async def echo(reader, writer):
            writer.write(b"pong:" + await reader.read(100))
            await writer.drain()
            writer.close()
        server = await asyncio.start_server(echo, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        async def resolve(host, port, **_):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in names[host]]
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
        box = Sandbox(tmp_path, egress=EgressProxy(grants("*").allows_host, frozenset({port}), connect=connect_public))

        async def ask(host):
            result = await box.run([sys.executable, "-c", CLIENT, f"{host}:{port}"])
            assert result.exit_code == 0, result.stderr
            return result.stdout.splitlines()
        inside, mixed = await ask("inside.test"), await ask("mixed.test")
        monkeypatch.setattr(egress, "is_public", lambda address: True)  # as if this machine had a public address
        own = await ask("own.test")
        real = asyncio.open_connection

        async def elsewhere(host, port):
            reader, writer = await real(host, port, local_addr=("127.0.0.2", 0))
            return reader, writer
        monkeypatch.setattr(asyncio, "open_connection", elsewhere)
        far = await ask("far.test")
        await box.aclose()
        server.close()
        return inside, mixed, own, far
    inside, mixed, own, far = asyncio.run(go())
    assert inside == mixed == own == ["HTTP/1.1 403 EgressForbidden", '{"error": "EgressForbidden", "reason": "address_not_public"}']
    assert far == ["HTTP/1.1 200 Connection established", "pong:ping"]
