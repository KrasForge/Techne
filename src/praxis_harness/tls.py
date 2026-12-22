"""TLS files that are replaced while the worker runs.

cert-manager renews short-lived certificates in place. Both directions follow the files: every
request to the registry uses the current client certificate, and the listener takes the renewed
server certificate for new handshakes. A half-written or unreadable file keeps the previous one.
"""

import asyncio
import os
import ssl
from typing import Any

from praxis.transport.http import HTTPTransport


def _stamp(files: tuple[str, ...]) -> tuple[tuple[int, int], ...]:
    return tuple((s.st_mtime_ns, s.st_ino) for s in map(os.stat, files))


class ClientTLS:
    def __init__(self, ca_file: str | None, certfile: str | None, keyfile: str | None):
        self.ca_file, self.certfile, self.keyfile = ca_file, certfile, keyfile
        self.files = tuple(f for f in (ca_file, certfile, keyfile) if f)
        self._stamp: Any = None
        self._context: ssl.SSLContext | None = None

    def context(self) -> ssl.SSLContext:
        try:
            stamp = _stamp(self.files)
            if self._context is None or stamp != self._stamp:
                context = ssl.create_default_context(cafile=self.ca_file)
                context.minimum_version = ssl.TLSVersion.TLSv1_2
                if self.certfile is not None:
                    context.load_cert_chain(self.certfile, self.keyfile)
                self._context, self._stamp = context, stamp
        except OSError:  # ssl.SSLError is one too
            if self._context is None:
                raise
        assert self._context is not None
        return self._context


class RegistryTransport(HTTPTransport):
    """Praxis's transport with a client certificate that follows its files."""

    def __init__(self, base_url: str, token: str, tls: ClientTLS | None):
        super().__init__(base_url, headers={"Authorization": f"Bearer {token}"},
                         ssl_context=tls.context() if tls is not None else None)
        self.tls = tls

    async def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        if self.tls is not None:
            self.ssl_context = self.tls.context()
        return await super().request(method, path, body)


async def follow_server_certificate(context: ssl.SSLContext, certfile: str, keyfile: str, seconds: float = 30.0) -> None:
    """Load a renewed certificate into the live listener context. Runs until cancelled."""
    files = (certfile, keyfile)
    current = _stamp(files)
    while True:
        await asyncio.sleep(seconds)
        try:
            stamp = _stamp(files)
            if stamp == current:
                continue
            # A pair that does not match must not reach the live context.
            ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(certfile, keyfile)
            context.load_cert_chain(certfile, keyfile)
            current = stamp
        except OSError:
            continue
