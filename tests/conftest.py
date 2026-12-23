import json
import shutil
import subprocess
import sys

import pytest
from praxis.transport.http import TransportError


def bwrap_usable() -> bool:
    if sys.platform != "linux" or shutil.which("bwrap") is None:
        return False
    return subprocess.run(["bwrap", "--unshare-all", "--ro-bind", "/", "/", "true"], capture_output=True).returncode == 0


requires_bwrap = pytest.mark.skipif(not bwrap_usable(), reason="Bubblewrap with unprivileged user namespaces required")


class ASGITransport:
    """In-process JSONTransport over an ASGI app, with the given bearer credential."""

    def __init__(self, app, token: str):
        self.app = app
        self.token = token

    async def request(self, method, path, body=None):
        sent = []

        async def receive():
            return {"type": "http.request", "body": json.dumps(body).encode()}

        async def send(message):
            sent.append(message)

        await self.app({"type": "http", "method": method, "path": path, "query_string": b"",
                        "headers": [(b"authorization", f"Bearer {self.token}".encode())]}, receive, send)
        if sent[0]["status"] >= 400:
            raise TransportError(json.loads(sent[1]["body"])["error"]["code"], sent[0]["status"])
        return json.loads(sent[1]["body"])
