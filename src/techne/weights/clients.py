"""Consumers of the unified daemon: Modulo semantic search and Noesis ingest extractors (MODEL-02).

Both keep the daemon's per-result metadata (``model_id``, ``weight_sha256``, ``prediction_mode``)
next to what they store. After a model upgrade, ``stale`` and ``extractor_diff`` name exactly the
entries to rebuild.
"""

import math
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from techne.contract import ContractError

SENTENCE = re.compile(r"(?<=[.!?])\s+")


class DaemonClient:
    """Talks to the daemon over a Unix socket (``uds``) or loopback HTTP with a bearer token."""

    def __init__(self, base_url: str = "http://daemon", *, uds: str | None = None, bearer: str | None = None,
                 transport: httpx.AsyncBaseTransport | None = None):
        headers = {"authorization": f"Bearer {bearer}"} if bearer else {}
        transport = transport or (httpx.AsyncHTTPTransport(uds=uds) if uds else None)
        self.http = httpx.AsyncClient(base_url=base_url, headers=headers, transport=transport, timeout=30)

    async def _post(self, path: str, model: str, inputs: list[str]) -> dict[str, Any]:
        response = await self.http.post(path, json={"model": model, "inputs": inputs})
        if response.status_code != 200:
            raise ContractError(response.json().get("error", {}).get("code", "daemon_error"))
        data: dict[str, Any] = response.json()
        return data

    async def embed(self, model: str, inputs: list[str]) -> dict[str, Any]:
        return await self._post("/v1/embed", model, inputs)

    async def classify(self, model: str, inputs: list[str]) -> dict[str, Any]:
        return await self._post("/v1/classify", model, inputs)

    async def aclose(self) -> None:
        await self.http.aclose()


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b)) / ((math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))) or 1)


@dataclass
class ModuloSemanticSearch:
    """Modulo's semantic index: vectors from the shared daemon, each stamped with its weights."""

    client: DaemonClient
    model: str
    entries: dict[str, tuple[list[float], str]] = field(default_factory=dict)

    async def index(self, documents: dict[str, str]) -> None:
        ids = sorted(documents)
        reply = await self.client.embed(self.model, [documents[i] for i in ids])
        if reply["status"] != "ok":
            raise ContractError(reply["reason"])
        for doc_id, result in zip(ids, reply["results"]):
            self.entries[doc_id] = (result["vector"], result["weight_sha256"])

    async def search(self, query: str, k: int = 3) -> list[tuple[str, float]]:
        reply = await self.client.embed(self.model, [query])
        if reply["status"] != "ok":
            raise ContractError(reply["reason"])
        vector, digest = reply["results"][0]["vector"], reply["results"][0]["weight_sha256"]
        scored = [(doc_id, round(_cosine(vector, v), 6)) for doc_id, (v, d) in self.entries.items() if d == digest]
        return sorted(scored, key=lambda s: (-s[1], s[0]))[:k]

    def stale(self, current_sha256: str) -> list[str]:
        return sorted(doc_id for doc_id, (_, digest) in self.entries.items() if digest != current_sha256)


@dataclass
class NoesisIngest:
    """Noesis's ClaimDetector, StanceClassifier and FrameClassifier on the shared daemon."""

    client: DaemonClient
    claim_model: str
    stance_model: str
    frame_model: str

    async def ingest(self, document_id: str, text: str) -> list[dict[str, Any]]:
        sentences = [s for s in SENTENCE.split(text.strip()) if s]
        claims = await self.client.classify(self.claim_model, sentences)
        records = []
        candidates = []
        for index, (sentence, result) in enumerate(zip(sentences, claims["results"])):
            record: dict[str, Any] = {"record_id": f"{document_id}#s{index}", "sentence": sentence,
                                      "extractors": {"claim": self._meta(claims, result)}}
            records.append(record)
            if result.get("label") == "claim":
                candidates.append(record)
        if candidates:
            texts = [r["sentence"] for r in candidates]
            for name, model in (("stance", self.stance_model), ("frame", self.frame_model)):
                reply = await self.client.classify(model, texts)
                for record, result in zip(candidates, reply["results"]):
                    record["extractors"][name] = self._meta(reply, result)
        return records

    @staticmethod
    def _meta(reply: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        meta = {key: result.get(key) for key in ("model_id", "weight_sha256", "prediction_mode",
                                                  "calibrated_confidence", "abstained")}
        meta["label"] = result.get("label")
        if reply["status"] != "ok":
            meta.update({"degraded": True, "degraded_reason": reply["reason"]})
        return meta


def extractor_diff(before: list[dict[str, Any]], after: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministic per-record, per-extractor changes between two ingests of the same documents."""
    old = {r["record_id"]: r["extractors"] for r in before}
    new = {r["record_id"]: r["extractors"] for r in after}
    changes = []
    for record_id in sorted(old.keys() | new.keys()):
        a, b = old.get(record_id, {}), new.get(record_id, {})
        for extractor in sorted(a.keys() | b.keys()):
            x, y = a.get(extractor, {}), b.get(extractor, {})
            fields = sorted(k for k in x.keys() | y.keys() if x.get(k) != y.get(k))
            if fields:
                changes.append({"record_id": record_id, "extractor": extractor, "fields": fields,
                                "before": {k: x.get(k) for k in fields}, "after": {k: y.get(k) for k in fields}})
    return {"changes": changes, "rebuild": sorted({c["record_id"] for c in changes})}
