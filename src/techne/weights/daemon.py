"""The unified local embedding and classifier daemon (MODEL-02).

One versioned service replaces per-application model loaders. It listens on a Unix socket, or on
loopback HTTP with a required bearer token. Batch endpoints:

- ``POST /v1/embed`` ``{"model", "inputs": [text, ...]}``
- ``POST /v1/classify`` ``{"model", "inputs": [text, ...]}``
- ``GET /v1/models``: each model's status, ``available`` or ``degraded``.

Every result carries ``{model_id, weight_sha256, prediction_mode, calibrated_confidence, abstained}``,
so a consumer can tell exactly which weights produced a stored vector or label and rebuild only
what an upgrade touches. Loaded heads are pooled by weight digest: two model ids or two consumers
on the same weights share one resident matrix.

A model whose pinned weights are missing or don't verify is ``degraded``. Its requests return HTTP
200 with ``status: "degraded"``, ``reason: "classifier_unavailable"`` (or ``embedder_unavailable``)
and abstained items. A consumer never gets a guessed label, which matches Noesis's evidence
contract for degraded extractors.
"""

import hmac
import json
from typing import Any

from techne.contract import ContractError
from techne.weights.heads import Head
from techne.weights.registry import Registry, verify

MAX_BATCH = 256
MAX_TEXT = 32 * 1024


class ModelPool:
    """Loads each verified head once per weight digest."""

    def __init__(self, registry: Registry):
        self.registry = registry
        self.heads: dict[str, Head] = {}
        self.loads = 0

    def head(self, model_id: str) -> Head:
        manifest = self.registry.get(model_id)
        if manifest.task not in ("embedding", "classifier"):
            raise ContractError("wrong_model_task", f"{model_id} is a {manifest.task} model")
        digest = manifest.weights[0].sha256
        cached = self.heads.get(digest)
        if cached is not None and cached.manifest.task == manifest.task and cached.manifest.head == manifest.head:
            return cached
        verify(manifest)
        head = Head.load(manifest)
        self.loads += 1
        self.heads[digest] = head
        return head

    @property
    def resident_bytes(self) -> int:
        return sum(h.resident_bytes for h in self.heads.values())

    def status(self, model_id: str) -> str:
        try:
            verify(self.registry.get(model_id))
        except ContractError:
            return "degraded"
        return "available"


def degraded(model_id: str, task: str, expected_sha256: str, count: int) -> dict[str, Any]:
    reason = "classifier_unavailable" if task == "classifier" else "embedder_unavailable"
    item = {"model_id": model_id, "weight_sha256": expected_sha256, "prediction_mode": task,
            "calibrated_confidence": None, "abstained": True, "degraded": True}
    return {"status": "degraded", "reason": reason, "model_id": model_id, "results": [dict(item) for _ in range(count)]}


class Daemon:
    """ASGI app. ``bearer`` is required for TCP listeners; a Unix socket relies on file permissions."""

    def __init__(self, pool: ModelPool, *, bearer: str | None = None):
        self.pool = pool
        self.bearer = bearer

    def handle(self, operation: str, body: Any) -> dict[str, Any]:
        if not isinstance(body, dict) or not isinstance(body.get("model"), str):
            raise ContractError("invalid_request", "model required")
        inputs = body.get("inputs")
        if not isinstance(inputs, list) or not 0 < len(inputs) <= MAX_BATCH or not all(
                isinstance(x, str) and len(x) <= MAX_TEXT for x in inputs):
            raise ContractError("invalid_request", f"inputs must be 1..{MAX_BATCH} strings")
        manifest = self.pool.registry.get(body["model"])
        task = "embedding" if operation == "embed" else "classifier"
        if manifest.task != task:
            raise ContractError("wrong_model_task", f"{manifest.model_id} is a {manifest.task} model")
        try:
            head = self.pool.head(manifest.model_id)
        except ContractError as exc:
            if exc.code not in ("weight_hash_mismatch", "model_unavailable"):
                raise
            return degraded(manifest.model_id, task, manifest.weights[0].sha256, len(inputs))
        meta = {"model_id": manifest.model_id, "weight_sha256": head.weight_sha256, "prediction_mode": task}
        if task == "embedding":
            results = [{**meta, "calibrated_confidence": None, "abstained": False, "vector": head.embed(x)}
                       for x in inputs]
        else:
            results = [{**meta, **head.classify(x)} for x in inputs]
        return {"status": "ok", "model_id": manifest.model_id, "results": results}

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        status = 200
        payload: dict[str, Any] = {}
        if self.bearer is not None and not hmac.compare_digest(
                headers.get(b"authorization", b""), f"Bearer {self.bearer}".encode()):
            status, payload = 401, {"error": {"code": "unauthorized"}}
        elif scope["method"] == "GET" and scope["path"] == "/v1/models":
            payload = {"models": [{"model_id": m.model_id, "task": m.task, "weight_sha256": m.weights[0].sha256,
                                   "status": self.pool.status(m.model_id)}
                                  for m in self.pool.registry.manifests.values() if m.task != "chat"]}
        elif scope["method"] == "POST" and scope["path"] in ("/v1/embed", "/v1/classify"):
            raw = bytearray()
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                raw.extend(message.get("body", b""))
                if not message.get("more_body") or len(raw) > MAX_BATCH * MAX_TEXT:
                    break
            try:
                payload = self.handle(scope["path"].rsplit("/", 1)[1], json.loads(raw))
            except ValueError as exc:
                code = exc.code if isinstance(exc, ContractError) else "invalid_request"
                status, payload = (404 if code == "model_unavailable" else 422), {"error": {"code": code}}
        else:
            status, payload = 404, {"error": {"code": "not_found"}}
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": json.dumps(payload).encode()})


async def serve(registry: Registry, *, uds: str | None = None, host: str = "127.0.0.1", port: int = 8300,
                bearer: str | None = None) -> None:
    import uvicorn

    if uds is None and bearer is None:
        raise ContractError("unauthenticated_listener", "an HTTP listener requires a bearer token; or use --uds")
    if uds is None and host not in ("127.0.0.1", "::1", "localhost"):
        raise ContractError("unauthenticated_listener", "the daemon listens on loopback or a Unix socket only")
    app = Daemon(ModelPool(registry), bearer=bearer if uds is None else None)
    await uvicorn.Server(uvicorn.Config(app, host=host, port=port, uds=uds, lifespan="off", server_header=False)).serve()
