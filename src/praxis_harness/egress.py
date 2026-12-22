"""Domain-scoped egress for sandboxed commands.

Bubblewrap can only share the whole network or none. For a grant that names hosts, the sandbox keeps
its empty network namespace and gets one way out: a UNIX socket, bound into it, on which the worker
runs this proxy. It speaks HTTP ``CONNECT`` only and opens a tunnel only to a host inside a
``network:connect`` grant. Tools talk TCP, not UNIX sockets, so ``RELAY`` runs next to the command
inside the sandbox and carries loopback connections to the socket.
"""

import asyncio
import contextlib
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path

import certifi

HEAD_LIMIT = 8 * 1024
CONNECT_TIMEOUT_S = 15.0
MOUNT = "/run/praxis-egress"
RELAY_PORT = 3128
PROXY_URL = f"http://127.0.0.1:{RELAY_PORT}"
# The sandbox has no /etc, so it also gets the certificates to check the far end with.
PROXY_ENV = {**{name: PROXY_URL for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")},
             "SSL_CERT_FILE": f"{MOUNT}/ca.pem"}

# Runs inside the sandbox as `python -I -S -c RELAY argv...`: forwards 127.0.0.1:3128 to the socket
# while the command runs, then exits with the command's own code (128+n for a signal, as a shell does).
RELAY = f"""
import socket, subprocess, sys, threading
def pump(a, b):
    try:
        while data := a.recv(65536):
            b.sendall(data)
    except OSError:
        pass
    try:
        b.shutdown(socket.SHUT_WR)
    except OSError:
        pass
def carry(client):
    with client, socket.socket(socket.AF_UNIX) as proxy:
        proxy.connect("{MOUNT}/proxy.sock")
        up = threading.Thread(target=pump, args=(client, proxy), daemon=True)
        up.start()
        pump(proxy, client)
        up.join()
def accept(server):
    while True:
        threading.Thread(target=carry, args=(server.accept()[0],), daemon=True).start()
server = socket.create_server(("127.0.0.1", {RELAY_PORT}))
threading.Thread(target=accept, args=(server,), daemon=True).start()
try:
    code = subprocess.call(sys.argv[1:])
except OSError as exc:
    print(exc, file=sys.stderr)
    code = 127
sys.exit(code if code >= 0 else 128 - code)
"""


class EgressProxy:
    """One proxy per attempt. ``allows`` decides by host name; the port must be in ``ports``."""

    def __init__(self, allows: Callable[[str], bool], ports: frozenset[int] = frozenset({443})):
        self.allows = allows
        self.ports = ports
        self.directory: Path | None = None
        self.refused: list[str] = []
        self._server: asyncio.Server | None = None
        self._lock = asyncio.Lock()
        self._tunnels: set[asyncio.Task[None]] = set()

    async def start(self) -> Path:
        """Listen, and return the directory that holds the socket."""
        async with self._lock:
            if self.directory is None:
                directory = Path(tempfile.mkdtemp(prefix="egress-"))  # 0700, and short: a socket path has 108 bytes
                shutil.copyfile(certifi.where(), directory / "ca.pem")
                self._server = await asyncio.start_unix_server(self._accept, directory / "proxy.sock", limit=HEAD_LIMIT)
                self.directory = directory
            return self.directory

    async def aclose(self) -> None:
        if self._server is not None:
            self._server.close()
        for task in list(self._tunnels):
            task.cancel()
        await asyncio.gather(*self._tunnels, return_exceptions=True)
        if self.directory is not None:
            shutil.rmtree(self.directory, ignore_errors=True)
            self.directory = None

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tunnels.add(task)
        try:
            await self._serve(reader, writer)
        except (OSError, TimeoutError, asyncio.CancelledError):
            pass
        finally:
            self._tunnels.discard(task)
            writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), CONNECT_TIMEOUT_S)
            method, target, _ = head.split(b"\r\n", 1)[0].decode("ascii").split(" ")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
            await self._refuse(writer, "400 Bad Request", "malformed request")
            return
        if method != "CONNECT":
            await self._refuse(writer, "405 Method Not Allowed", "only CONNECT (https) is available")
            return
        host, _, port = target.rpartition(":")
        host = host.removeprefix("[").removesuffix("]")
        if not port.isdecimal() or int(port) not in self.ports or not self.allows(host):
            self.refused.append(target)
            await self._refuse(writer, "403 Forbidden", "egress_not_granted")
            return
        try:
            upstream, sink = await asyncio.wait_for(asyncio.open_connection(host, int(port)), CONNECT_TIMEOUT_S)
        except (OSError, TimeoutError):
            await self._refuse(writer, "502 Bad Gateway", "upstream unreachable")
            return
        try:
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            await asyncio.gather(self._pump(reader, sink), self._pump(upstream, writer))
        finally:
            sink.close()

    @staticmethod
    async def _refuse(writer: asyncio.StreamWriter, status: str, reason: str) -> None:
        body = reason.encode() + b"\n"
        writer.write(f"HTTP/1.1 {status}\r\nX-Praxis-Egress: {reason}\r\nContent-Length: {len(body)}\r\n"
                     "Connection: close\r\n\r\n".encode() + body)
        await writer.drain()

    @staticmethod
    async def _pump(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError):
            while data := await source.read(65536):
                sink.write(data)
                await sink.drain()
            if sink.can_write_eof():
                sink.write_eof()
