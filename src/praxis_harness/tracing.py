"""Client spans for the worker's outgoing HTTP calls (Praxis does its own, ``praxis.observability.spans``).

A dispatch arrives with a ``traceparent``. The run it starts inherits that context, so every MCP and
model request of the run is a child of the dispatch, however much later it happens.
"""

from typing import Any

import httpx
from praxis.observability.spans import client_span, finish


class TracedClient(httpx.AsyncClient):
    """``forward`` sends the trace on. It is for services of our own; a model provider gets a span here
    but no header, because our trace IDs are none of its business."""

    def __init__(self, *, forward: bool, **options: Any):
        # Not a transport: with one of its own, httpx no longer reads HTTPS_PROXY.
        super().__init__(**options)
        self.forward = forward

    async def send(self, request: httpx.Request, **options: Any) -> httpx.Response:
        with client_span(request.method, request.url.host, request.url.port) as span:
            if span is not None and self.forward:
                request.headers["traceparent"] = span.context.traceparent
            response = await super().send(request, **options)
            finish(span, response.status_code)
            return response
