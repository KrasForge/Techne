"""Embedding and classifier heads served by the unified daemon (MODEL-02).

A head is a ``model-manifest.v1`` with ``task = "embedding"`` or ``"classifier"`` and a closed
``[head]`` table. Its single weight file is a little-endian float32 matrix of ``features`` rows by
``dimensions`` (embedding) or ``len(labels)`` columns (classifier). A classifier file also has a
bias row at the end. Text is featurized by ``hashed-ngram-v1`` (lowercased word unigrams and
bigrams, hashed with BLAKE2b into ``features`` buckets). Everything is pure Python and
deterministic: the same input on the same weights gives the same bytes on every run.

A classifier applies temperature-scaled softmax. Below ``confidence_floor`` it abstains rather than
force a label.
"""

import hashlib
import math
import re
import struct
from dataclasses import dataclass
from typing import Any

from techne.contract import ContractError, closed, require
from techne.weights.manifest import ModelManifest

FEATURIZER = "hashed-ngram-v1"
WORD = re.compile(r"[a-z0-9]+")


def features(text: str, buckets: int) -> list[int]:
    words = WORD.findall(text.lower())
    grams = words + [f"{a} {b}" for a, b in zip(words, words[1:])]
    return [int.from_bytes(hashlib.blake2b(g.encode(), digest_size=8).digest(), "little") % buckets for g in grams]


def validate_head(task: str, head: dict[str, Any]) -> None:
    code = "invalid_model_manifest"
    if task == "chat":
        require(not head, code, "a chat model has no [head]")
        return
    if task == "embedding":
        closed(head, code, "head", {"featurizer", "features", "dimensions"})
        require(type(head["dimensions"]) is int and head["dimensions"] > 0, code, "head.dimensions")
    else:
        closed(head, code, "head", {"featurizer", "features", "labels", "confidence_floor", "temperature"})
        labels = head["labels"]
        require(isinstance(labels, list) and len(labels) >= 2 and len(set(labels)) == len(labels)
                and all(isinstance(x, str) and x for x in labels), code, "head.labels")
        require(isinstance(head["confidence_floor"], (int, float)) and 0 <= head["confidence_floor"] < 1, code,
                "head.confidence_floor")
        require(isinstance(head["temperature"], (int, float)) and head["temperature"] > 0, code, "head.temperature")
    require(head["featurizer"] == FEATURIZER, code, f"head.featurizer must be {FEATURIZER}")
    require(type(head["features"]) is int and 16 <= head["features"] <= 1 << 20, code, "head.features")


def matrix_bytes(rows: list[list[float]]) -> bytes:
    return b"".join(struct.pack(f"<{len(r)}f", *r) for r in rows)


@dataclass
class Head:
    """One loaded weight matrix. Shared by every alias that pins the same digest."""

    manifest: ModelManifest
    rows: list[tuple[float, ...]]
    bias: tuple[float, ...]

    @property
    def weight_sha256(self) -> str:
        return self.manifest.weights[0].sha256

    @property
    def resident_bytes(self) -> int:
        return (len(self.rows) * len(self.rows[0]) + len(self.bias)) * 4

    @classmethod
    def load(cls, manifest: ModelManifest) -> "Head":
        validate_head(manifest.task, manifest.head)
        raw = manifest.weight_path(manifest.weights[0]).read_bytes()
        width = manifest.head["dimensions"] if manifest.task == "embedding" else len(manifest.head["labels"])
        count = manifest.head["features"] + (1 if manifest.task == "classifier" else 0)
        require(len(raw) == count * width * 4, "weight_hash_mismatch", "head matrix has the wrong shape")
        values = struct.unpack(f"<{count * width}f", raw)
        rows = [tuple(values[i * width:(i + 1) * width]) for i in range(count)]
        bias = rows.pop() if manifest.task == "classifier" else ()
        return cls(manifest, rows, bias)

    def _sum(self, text: str) -> list[float]:
        width = len(self.rows[0])
        total = list(self.bias) if self.bias else [0.0] * width
        for index in features(text, len(self.rows)):
            row = self.rows[index]
            for j in range(width):
                total[j] += row[j]
        return total

    def embed(self, text: str) -> list[float]:
        if self.manifest.task != "embedding":
            raise ContractError("wrong_model_task", f"{self.manifest.model_id} is a {self.manifest.task} model")
        vector = self._sum(text)
        norm = math.sqrt(sum(v * v for v in vector)) or 1.0
        return [v / norm for v in vector]

    def classify(self, text: str) -> dict[str, Any]:
        if self.manifest.task != "classifier":
            raise ContractError("wrong_model_task", f"{self.manifest.model_id} is a {self.manifest.task} model")
        logits = self._sum(text)
        scaled = [v / self.manifest.head["temperature"] for v in logits]
        peak = max(scaled)
        exps = [math.exp(v - peak) for v in scaled]
        probabilities = [e / sum(exps) for e in exps]
        best = max(range(len(probabilities)), key=lambda i: (probabilities[i], -i))
        confidence = probabilities[best]
        abstained = confidence < self.manifest.head["confidence_floor"]
        return {"label": None if abstained else self.manifest.head["labels"][best],
                "calibrated_confidence": round(confidence, 6), "abstained": abstained,
                "logits": [round(v, 6) for v in logits]}
