"""Domain-scoped egress for sandboxed commands.

Bubblewrap can only share the whole network or none. For a grant that names hosts, the sandbox keeps
its empty network namespace and gets one way out: a UNIX socket, bound into it, on which the worker
runs this proxy. It speaks HTTP ``CONNECT`` only and opens a tunnel only to a host inside a
``network:connect`` grant. Tools talk TCP, not UNIX sockets, so ``RELAY`` runs next to the command
inside the sandbox and carries loopback connections to the socket.

Credentials stay out here too (TECHNE-205). The sandbox only ever holds a handle, ``phantom_<hex>``. For the
hosts a secret is meant for, the proxy ends TLS itself, with a certificate authority made for this attempt that
only this sandbox trusts, and puts the real value into the ``Authorization`` or ``x-api-key`` header on its way
out. Every other host is a blind tunnel. Answers are scrubbed of the values on their way back in.
"""

import asyncio
import base64
import binascii
import contextlib
import datetime
import ipaddress
import json
import secrets
import shutil
import socket
import ssl
import tempfile
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

import certifi
import h11
import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from praxis.kernel.capabilities import Resource, scope_contains

from praxis_harness.github import HOSTS, GitHub, Refused
from praxis_harness.scrub import StreamScrubber

Connect = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]
HEAD_LIMIT = 8 * 1024
CONNECT_TIMEOUT_S = 15.0
MOUNT = "/run/praxis-egress"
RELAY_PORT = 3128
PROXY_URL = f"http://127.0.0.1:{RELAY_PORT}"
# The sandbox has no /etc, so it also gets the certificates to check the far end with.
PROXY_ENV = {**{name: PROXY_URL for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")},
             **{name: f"{MOUNT}/ca.pem" for name in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
                                                     "GIT_SSL_CAINFO", "NODE_EXTRA_CA_CERTS")},
             # A workspace may hold no links, so a clone gets plain files in their place.
             "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.symlinks", "GIT_CONFIG_VALUE_0": "false"}
CREDENTIAL_HEADERS = frozenset({"authorization", "x-api-key"})
HOP_HEADERS = frozenset({"connection", "keep-alive", "proxy-connection", "proxy-authorization", "te", "trailer",
                         "transfer-encoding", "upgrade", "content-length", "content-encoding", "host",
                         "accept-encoding", "expect"})
MAX_REQUEST = 32 * 1024 * 1024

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


@dataclass(frozen=True)
class Phantom:
    """A secret as the proxy knows it: the handle the sandbox holds, the value, and the hosts it is for."""

    value: str
    hosts: tuple[str, ...]
    handle: str

    @classmethod
    def issue(cls, value: str, hosts: Iterable[str]) -> "Phantom":
        return cls(value, tuple(hosts), f"phantom_{secrets.token_hex(16)}")

    def serves(self, host: str) -> bool:
        return any(scope_contains(Resource.NETWORK, scope, host) for scope in self.hosts)


class EgressForbidden(ValueError):
    pass


NAT64 = ipaddress.ip_network("64:ff9b::/96")


def is_public(address: str) -> bool:
    """Neither this machine nor its networks, also not behind an IPv6 address that stands for an IPv4 one."""
    ip = ipaddress.ip_address(address.partition("%")[0])
    if isinstance(ip, ipaddress.IPv6Address):
        inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None) \
            or (ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF) if ip in NAT64 else None)
        if inner is not None:
            ip = inner
    return ip.is_global and not ip.is_multicast


async def connect_public(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Opens a connection to a public address of ``host``. It connects to the address that it checked, so a second answer
    of the name server changes nothing."""
    found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(str(entry[4][0]) for entry in found))
    if not addresses or not all(is_public(a) for a in addresses):
        raise EgressForbidden("address_not_public")
    for n, address in enumerate(addresses):
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(address, port), CONNECT_TIMEOUT_S / len(addresses))
        except (OSError, TimeoutError):
            if n == len(addresses) - 1:
                raise
            continue
        if writer.get_extra_info("sockname")[0] == writer.get_extra_info("peername")[0]:  # a public address of this machine
            writer.close()
            raise EgressForbidden("address_not_public")
        return reader, writer
    raise OSError("unreachable")


class _Authority:
    """A certificate authority for one attempt. Its key never leaves this process."""

    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Techne egress, this attempt only")])
        usage = x509.KeyUsage(False, False, False, False, False, True, True, False, False)
        self.certificate = self._sign(self.name, self.key.public_key(), [
            (x509.BasicConstraints(ca=True, path_length=0), True), (usage, True)])
        self.pem = self.certificate.public_bytes(serialization.Encoding.PEM)
        self.contexts: dict[str, ssl.SSLContext] = {}

    def _sign(self, subject: x509.Name, key: ec.EllipticCurvePublicKey,
              extensions: list[tuple[x509.ExtensionType, bool]]) -> x509.Certificate:
        now = datetime.datetime.now(datetime.timezone.utc)
        builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(self.name).public_key(key)
                   .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=5))
                   .not_valid_after(now + datetime.timedelta(days=7))
                   .add_extension(x509.SubjectKeyIdentifier.from_public_key(key), False)
                   .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key()), False))
        for extension, critical in extensions:
            builder = builder.add_extension(extension, critical)
        return builder.sign(self.key, hashes.SHA256())

    def context(self, host: str, directory: Path) -> ssl.SSLContext:
        if host not in self.contexts:
            key = ec.generate_private_key(ec.SECP256R1())
            subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "techne-egress")])
            leaf = self._sign(subject, key.public_key(), [
                (x509.SubjectAlternativeName([x509.DNSName(host)]), False),
                (x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)])
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.set_alpn_protocols(["http/1.1"])
            with tempfile.NamedTemporaryFile(dir=directory, suffix=".pem") as pem:  # ssl reads only files
                pem.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption()))
                pem.write(leaf.public_bytes(serialization.Encoding.PEM))
                pem.flush()
                context.load_cert_chain(pem.name)
            self.contexts[host] = context
        return self.contexts[host]


class EgressProxy:
    """One proxy per attempt. ``allows`` decides by host name; the port must be in ``ports``. ``phantoms`` are
    the attempt's secrets; ``verify`` is how the proxy checks the far end of a connection it puts one into.
    ``connect`` opens the blind tunnels, for a caller that has rules about addresses too."""

    def __init__(self, allows: Callable[[str], bool], ports: frozenset[int] = frozenset({443}),
                 phantoms: Iterable[Phantom] = (), verify: ssl.SSLContext | None = None,
                 connect: Connect | None = None, policy: GitHub | None = None):
        self.policy = policy  # what a secret may do on GitHub
        self.allows = allows
        self.ports = ports
        self.phantoms = tuple(phantoms)
        self.verify = verify
        self.connect = connect or asyncio.open_connection
        self.authority = _Authority() if self.phantoms else None
        self._private: Path | None = None
        self._encoded: set[str] = set()
        self.directory: Path | None = None
        self.refused: list[str] = []
        self._server: asyncio.Server | None = None
        self._lock = asyncio.Lock()
        self._tunnels: set[asyncio.Task[None]] = set()

    @property
    def environment(self) -> dict[str, str]:
        if self.policy is None or not self.phantoms:
            return PROXY_ENV
        settings = {"core.symlinks": "false", **self.policy.git_config()}
        numbered = {f"GIT_CONFIG_{part}_{n}": text for n, pair in enumerate(settings.items()) for part, text in zip(("KEY", "VALUE"), pair)}
        return {**PROXY_ENV, **self.policy.environment(), "GIT_CONFIG_COUNT": str(len(settings)), **numbered}

    async def start(self) -> Path:
        """Listen, and return the directory that holds the socket."""
        async with self._lock:
            if self.directory is None:
                directory = Path(tempfile.mkdtemp(prefix="egress-"))  # 0700, and short: a socket path has 108 bytes
                shutil.copyfile(certifi.where(), directory / "ca.pem")
                if self.authority is not None:
                    self._private = Path(tempfile.mkdtemp(prefix="egress-keys-"))  # not the directory the sandbox sees
                    with (directory / "ca.pem").open("ab") as bundle:
                        bundle.write(b"\n" + self.authority.pem)
                self._server = await asyncio.start_unix_server(self._accept, directory / "proxy.sock", limit=HEAD_LIMIT)
                self.directory = directory
            return self.directory

    async def aclose(self) -> None:
        if self._server is not None:
            self._server.close()
        for task in list(self._tunnels):
            task.cancel()
        await asyncio.gather(*self._tunnels, return_exceptions=True)
        for directory in (self.directory, self._private):
            if directory is not None:
                shutil.rmtree(directory, ignore_errors=True)
        self.directory = self._private = None

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tunnels.add(task)
        try:
            await self._serve(reader, writer)
        except (OSError, TimeoutError, asyncio.CancelledError, h11.RemoteProtocolError):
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
            await self._refuse(writer, "403 EgressForbidden", "egress_not_granted")
            return
        if self.authority is not None and any(p.serves(host) for p in self.phantoms):
            assert self._private is not None
            context = self.authority.context(host, self._private)
            # No await between the two: the client's hello must reach the TLS layer, not our reader.
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.start_tls(context)
            await self._carry(host, int(port), reader, writer)
            return
        try:
            upstream, sink = await asyncio.wait_for(self.connect(host, int(port)), CONNECT_TIMEOUT_S)
        except EgressForbidden as exc:
            self.refused.append(target)
            await self._refuse(writer, "403 EgressForbidden", str(exc))
            return
        except (OSError, TimeoutError):
            await self._refuse(writer, "502 Bad Gateway", "upstream unreachable")
            return
        try:
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            await asyncio.gather(self._pump(reader, sink), self._pump(upstream, writer))
        finally:
            sink.close()

    def _substitute(self, host: str, name: str, value: str) -> str:
        """The header as it goes out: a handle becomes its value, if it is this secret's host and header."""
        scheme, _, encoded = value.partition(" ")
        if name == "authorization" and scheme.lower() == "basic":
            with contextlib.suppress(binascii.Error, UnicodeDecodeError):
                plain = base64.b64decode(encoded.strip(), validate=True).decode()
                filled = self._fill(host, name, plain)
                if filled == plain:
                    return value
                sent = base64.b64encode(filled.encode()).decode()
                self._encoded.add(sent)  # an answer may echo the header as it was sent
                return f"{scheme} {sent}"
        return self._fill(host, name, value)

    def _fill(self, host: str, name: str, value: str) -> str:
        for phantom in self.phantoms:
            if phantom.handle in value:
                if name not in CREDENTIAL_HEADERS or not phantom.serves(host):
                    raise EgressForbidden("secret_not_for_this_destination")
                value = value.replace(phantom.handle, phantom.value)
        return value

    async def _carry(self, host: str, port: int, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Serve HTTP/1.1 requests of one connection to a host that secrets are for."""
        connection = h11.Connection(h11.SERVER, max_incomplete_event_size=64 * 1024)

        async def event() -> object:
            while (found := connection.next_event()) is h11.NEED_DATA:
                if connection.they_are_waiting_for_100_continue:
                    await send(h11.InformationalResponse(status_code=100, headers=[]))
                connection.receive_data(await reader.read(65536))
            return found

        async def send(*events: h11.Event) -> None:
            for item in events:
                writer.write(connection.send(item) or b"")
            await writer.drain()

        async def refuse(status: int, reason: str) -> None:
            body = json.dumps({"error": "EgressForbidden" if status == 403 else "EgressError", "reason": reason}).encode()
            await send(h11.Response(status_code=status, reason=b"EgressForbidden" if status == 403 else b"", headers=[
                ("content-type", "application/json"), ("content-length", str(len(body))), ("connection", "close")]),
                h11.Data(data=body), h11.EndOfMessage())

        authority = host if port == 443 else f"{host}:{port}"
        async with httpx.AsyncClient(verify=self.verify or True, follow_redirects=False,
                                     timeout=httpx.Timeout(120.0, connect=CONNECT_TIMEOUT_S)) as client:
            while isinstance(request := await event(), h11.Request):
                headers = [(k.decode().lower(), v.decode("latin-1")) for k, v in request.headers]
                named = {v.lower() for k, v in headers if k == "host"}
                body = bytearray()
                while isinstance(part := await event(), h11.Data):
                    body += part.data
                    if len(body) > MAX_REQUEST:
                        await refuse(413, "request_too_large")
                        return
                if not named <= {host.lower(), f"{host}:{port}".lower()}:
                    self.refused.append(f"{authority} as {', '.join(sorted(named))}"[:200])
                    await refuse(403, "host_header_mismatch")
                    return
                try:
                    outgoing = [(k, self._substitute(host, k, v)) for k, v in headers if k not in HOP_HEADERS]
                except EgressForbidden as exc:
                    self.refused.append(authority)
                    await refuse(403, str(exc))
                    return
                outgoing.append(("accept-encoding", "identity"))  # a compressed echo could not be scrubbed
                target = request.target.decode("latin-1")
                if not target.startswith("/"):
                    await refuse(400, "origin_form_required")
                    return
                content = bytes(body)
                if self.policy is not None and host.lower() in HOSTS and any(
                        k in CREDENTIAL_HEADERS and (k, v) not in headers for k, v in outgoing):
                    # The far end has to read the body as the policy did.
                    outgoing += [(k, v) for k, v in headers if k == "content-encoding"]
                    try:
                        sent = await self.policy.check(client, host.lower(), request.method.decode(), target, outgoing, content)
                    except (Refused, KeyError, TypeError, httpx.HTTPError) as exc:
                        reason = str(exc) if isinstance(exc, Refused) else "github_unreadable_answer"
                        self.refused.append(f"{request.method.decode()} {authority}{target}"[:200])
                        await refuse(403, reason)
                        return
                    target, outgoing, content = sent.target, sent.headers, sent.body
                try:
                    async with client.stream(request.method.decode(), f"https://{authority}{target}", headers=outgoing,
                                             content=content or None) as answer:
                        await self._answer(answer, send, request.method == b"HEAD")
                except (httpx.HTTPError, httpx.InvalidURL):
                    if connection.our_state is h11.SEND_RESPONSE:
                        await refuse(502, "upstream_unreachable")
                    return
                if connection.our_state is not h11.DONE or connection.their_state is not h11.DONE:
                    return
                connection.start_next_cycle()

    async def _answer(self, answer: httpx.Response, send: Callable[..., Awaitable[None]],
                      bodiless: bool) -> None:
        values = [*(p.value for p in self.phantoms), *self._encoded]

        def clean(raw: bytes) -> bytes:
            scrubber = StreamScrubber(values)
            return scrubber.feed(raw) + scrubber.end()

        headers = [(k, clean(v)) for k, v in answer.headers.raw if k.decode().lower() not in HOP_HEADERS]
        await send(h11.Response(status_code=answer.status_code, headers=headers))
        if not bodiless and answer.status_code not in (204, 304):
            scrubber = StreamScrubber(values)
            async for chunk in answer.aiter_bytes():
                if out := scrubber.feed(chunk):
                    await send(h11.Data(data=out))
            if out := scrubber.end():
                await send(h11.Data(data=out))
        await send(h11.EndOfMessage())

    @staticmethod
    async def _refuse(writer: asyncio.StreamWriter, status: str, reason: str) -> None:
        body = json.dumps({"error": status.partition(" ")[2], "reason": reason}).encode() + b"\n"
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
