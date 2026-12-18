"""Reproducible fine-tuning over human-adjudicated gold sets (MODEL-03).

**``goldset.v1``** is a directory containing ``goldset.json`` and JSONL split files. The document
pins every split by SHA-256 and row count, declares the labels, the annotator pool, the agreement
metric and value, and the provenance of every export (``modulo_reviewer_inbox``,
``noesis_claim_ledger`` or ``synthetic``). It is signed with HMAC-SHA256 under a named key. Each row
holds ``{item_id, text, label, annotations: [{annotator, label}]}``, and its label must be the
annotators' majority.

Training refuses a synthetic-only dataset, and one without both a ``train`` and a ``test`` split
or whose splits share items or texts, with ``invalid_goldset_provenance``. The exception is a set
flagged ``experimental: true``. Its adapters carry the flag and can never take a production alias
(``experimental_not_promotable``).

**Training** fits a softmax-regression classifier head over ``hashed-ngram-v1`` features with
seeded SGD (Python's MT19937 for initialization and shuffling). It can warm-start from a base
head. The result is a MODEL-02 classifier ``model-manifest.v1`` plus a ``training-receipt.v1`` that
records the gold-set and split digests, the training code digest, the base weight digest, the
hyperparameters, the seed, the metrics and the adapter digest.

**Hardware tolerance:** training is pure-Python IEEE-754 double arithmetic in a fixed order, so the
same inputs give identical adapter bytes and metrics on any conforming CPython. The receipt still
records ``tolerance.metrics_abs = 1e-9`` as the documented comparison bound.
"""

import hashlib
import hmac
import json
import math
import platform
import random
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from techne.contract import ContractError, atomic_write, canonical, closed, is_sha256, pretty, require, sha256_file
from techne.weights import heads
from techne.weights.heads import FEATURIZER, Head, features
from techne.weights.manifest import ModelManifest
from techne.weights.manifest import load as load_manifest
from techne.weights.registry import verify

GOLDSET = "goldset.v1"
RECEIPT = "training-receipt.v1"
SOURCES = ("modulo_reviewer_inbox", "noesis_claim_ledger", "synthetic")
METRICS = ("percent_agreement", "fleiss_kappa")
TOLERANCE = 1e-9
PROVENANCE = "invalid_goldset_provenance"


def code_sha256() -> str:
    """Digest of the training code and the featurizer it depends on."""
    digest = hashlib.sha256()
    for module in (sys.modules[__name__], heads):
        digest.update(Path(str(module.__file__)).read_bytes())
    return digest.hexdigest()


def sign(document: dict[str, Any], key_id: str, secret: bytes) -> dict[str, Any]:
    body = {k: v for k, v in document.items() if k != "signature"}
    value = hmac.new(secret, canonical(body), hashlib.sha256).hexdigest()
    return {**body, "signature": {"key_id": key_id, "algorithm": "hmac-sha256", "value": value}}


def agreement(rows: list[dict[str, Any]], metric: str, labels: list[str]) -> float:
    if metric == "percent_agreement":
        per_item = []
        for row in rows:
            votes = [a["label"] for a in row["annotations"]]
            n = len(votes)
            pairs = sum(c * (c - 1) for c in Counter(votes).values())
            per_item.append(pairs / (n * (n - 1)))
        return sum(per_item) / len(per_item)
    # Fleiss' kappa.
    n_items = len(rows)
    proportions = Counter[str]()
    p_items = []
    for row in rows:
        counts = Counter(a["label"] for a in row["annotations"])
        n = sum(counts.values())
        proportions.update(counts)
        p_items.append(sum(c * (c - 1) for c in counts.values()) / (n * (n - 1)))
    total = sum(proportions.values())
    p_bar = sum(p_items) / n_items
    p_e = sum((proportions[label] / total) ** 2 for label in labels)
    return 1.0 if p_e == 1 else (p_bar - p_e) / (1 - p_e)


@dataclass(frozen=True)
class GoldSet:
    root: Path
    document: dict[str, Any]
    splits: dict[str, list[dict[str, Any]]]

    @property
    def labels(self) -> list[str]:
        return list(self.document["labels"])

    @property
    def experimental(self) -> bool:
        return bool(self.document.get("experimental", False))

    @property
    def sha256(self) -> str:
        return hashlib.sha256(canonical(self.document)).hexdigest()

    @classmethod
    def open(cls, root: Path, keyring: dict[str, bytes]) -> "GoldSet":
        try:
            document = json.loads((root / "goldset.json").read_text())
        except (OSError, ValueError) as exc:
            raise ContractError("invalid_goldset", str(exc)) from None
        closed(document, "invalid_goldset", "goldset", {"schema", "dataset_id", "labels", "annotators", "agreement",
                                                         "splits", "provenance", "signature"}, {"experimental"})
        require(document["schema"] == GOLDSET, "invalid_goldset", f"schema must be {GOLDSET}")
        signature = closed(document["signature"], "goldset_signature_invalid", "signature",
                           {"key_id", "algorithm", "value"})
        secret = keyring.get(signature["key_id"])
        require(secret is not None and signature["algorithm"] == "hmac-sha256", "goldset_signature_invalid",
                f"unknown key {signature['key_id']}")
        assert secret is not None
        expected = sign(document, signature["key_id"], secret)["signature"]["value"]
        require(hmac.compare_digest(expected, str(signature["value"])), "goldset_signature_invalid", "bad signature")
        labels = document["labels"]
        require(isinstance(labels, list) and len(labels) >= 2 and len(set(labels)) == len(labels), "invalid_goldset",
                "labels")
        annotators = closed(document["annotators"], "invalid_goldset", "annotators", {"pool", "min_per_item"})
        require(type(annotators["min_per_item"]) is int and annotators["min_per_item"] >= 2, PROVENANCE,
                "multi-annotator agreement requires at least 2 annotators per item")
        agreed = closed(document["agreement"], "invalid_goldset", "agreement", {"metric", "value"})
        require(agreed["metric"] in METRICS, "invalid_goldset", f"agreement.metric must be one of {METRICS}")
        splits: dict[str, list[dict[str, Any]]] = {}
        for name, entry in document["splits"].items():
            closed(entry, "invalid_goldset", f"splits.{name}", {"path", "sha256", "rows"})
            path = root / entry["path"]
            require(is_sha256(entry["sha256"]) and path.is_file() and path.resolve().is_relative_to(root.resolve()),
                    "goldset_hash_mismatch", f"split {name} missing")
            require(sha256_file(path) == entry["sha256"], "goldset_hash_mismatch", f"split {name}: digest differs")
            rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
            require(len(rows) == entry["rows"], "goldset_hash_mismatch", f"split {name}: row count differs")
            for row in rows:
                closed(row, "invalid_goldset", f"splits.{name} row", {"item_id", "text", "label", "annotations"})
                votes = [a["label"] for a in row["annotations"]]
                require(row["label"] in labels and len(votes) >= annotators["min_per_item"]
                        and len({a["annotator"] for a in row["annotations"]}) == len(votes)
                        and set(votes) <= set(labels), PROVENANCE, f"{row['item_id']}: annotations")
                top = Counter(votes).most_common()
                require(top[0][0] == row["label"] and (len(top) == 1 or top[0][1] > top[1][1]), PROVENANCE,
                        f"{row['item_id']}: label is not the annotators' majority")
            splits[name] = rows
        everything = [row for rows in splits.values() for row in rows]
        require(bool(everything), PROVENANCE, "empty gold set")
        measured = agreement(everything, agreed["metric"], labels)
        require(abs(measured - agreed["value"]) <= 1e-6, PROVENANCE,
                f"declared {agreed['metric']}={agreed['value']} but the annotations give {measured:.6f}")
        goldset = cls(root, document, splits)
        if not goldset.experimental:
            sources = document["provenance"]
            require(isinstance(sources, list) and len(sources) > 0 and all(s.get("kind") in SOURCES for s in sources),
                    PROVENANCE, "provenance")
            require(any(s["kind"] != "synthetic" for s in sources), PROVENANCE, "synthetic-only dataset")
            require({"train", "test"} <= set(splits), PROVENANCE, "unsplit dataset: train and test splits required")
            ids = [set(r["item_id"] for r in rows) for rows in splits.values()]
            texts = [set(r["text"] for r in rows) for rows in splits.values()]
            for i in range(len(ids)):
                for j in range(i + 1, len(ids)):
                    require(not ids[i] & ids[j] and not texts[i] & texts[j], PROVENANCE, "splits overlap")
        return goldset


@dataclass(frozen=True)
class Hyperparameters:
    epochs: int = 30
    learning_rate: float = 0.5
    l2: float = 1e-4
    features: int = 1024
    temperature: float = 1.0
    confidence_floor: float = 0.5

    def to_dict(self) -> dict[str, Any]:
        return {"epochs": self.epochs, "learning_rate": self.learning_rate, "l2": self.l2, "features": self.features,
                "temperature": self.temperature, "confidence_floor": self.confidence_floor}


def _softmax(logits: list[float]) -> list[float]:
    peak = max(logits)
    exps = [math.exp(v - peak) for v in logits]
    total = sum(exps)
    return [e / total for e in exps]


def macro_f1(gold: list[str], predicted: list[str | None], labels: list[str]) -> dict[str, Any]:
    per_label = {}
    for label in labels:
        tp = sum(g == label and p == label for g, p in zip(gold, predicted))
        fp = sum(g != label and p == label for g, p in zip(gold, predicted))
        fn = sum(g == label and p != label for g, p in zip(gold, predicted))
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        per_label[label] = {"precision": precision, "recall": recall,
                            "f1": 2 * precision * recall / (precision + recall) if precision + recall else 0.0}
    return {"macro_f1": sum(v["f1"] for v in per_label.values()) / len(labels),
            "accuracy": sum(g == p for g, p in zip(gold, predicted)) / len(gold), "per_label": per_label}


def train_head(goldset: GoldSet, params: Hyperparameters, seed: int,
               base: ModelManifest | None = None) -> tuple[list[list[float]], list[float]]:
    labels = goldset.labels
    width = len(labels)
    rng = random.Random(seed)
    if base is not None:
        verify(base)
        head = Head.load(base)
        require(base.task == "classifier" and base.head["labels"] == labels and base.head["features"] == params.features,
                "incompatible_base_model", "base head must share labels and feature count")
        weights = [list(row) for row in head.rows]
        bias = list(head.bias)
    else:
        weights = [[rng.gauss(0, 0.01) for _ in range(width)] for _ in range(params.features)]
        bias = [0.0] * width
    rows = [(features(r["text"], params.features), labels.index(r["label"])) for r in goldset.splits["train"]]
    for epoch in range(params.epochs):
        order = list(range(len(rows)))
        rng.shuffle(order)
        rate = params.learning_rate / (1 + epoch * 0.1)
        for index in order:
            active, target = rows[index]
            logits = list(bias)
            for f in active:
                for j in range(width):
                    logits[j] += weights[f][j]
            probabilities = _softmax(logits)
            for j in range(width):
                gradient = probabilities[j] - (1.0 if j == target else 0.0)
                bias[j] -= rate * gradient
                for f in active:
                    weights[f][j] -= rate * (gradient + params.l2 * weights[f][j])
    return weights, bias


def _pack(weights: list[list[float]], bias: list[float]) -> bytes:
    """float32 little-endian, bias row last: the MODEL-02 classifier head layout."""
    return heads.matrix_bytes(weights + [bias])


def train(goldset: GoldSet, out: Path, model_id: str, params: Hyperparameters, seed: int,
          base: ModelManifest | None = None) -> dict[str, Any]:
    """Train, write ``<model_id>.f32``, ``<model_id>.model.toml`` and ``<model_id>.receipt.json``."""
    weights, bias = train_head(goldset, params, seed, base)
    raw = _pack(weights, bias)
    out.mkdir(parents=True, exist_ok=True)
    weight_path = out / f"{model_id}.f32"
    atomic_write(weight_path, raw)
    manifest_text = (
        f'schema = "model-manifest.v1"\nmodel_id = "{model_id}"\ntask = "classifier"\nbackend = "reference"\n'
        + ("experimental = true\n" if goldset.experimental else "")
        + f'\n[[weights]]\npath = "{weight_path.name}"\nsha256 = "{hashlib.sha256(raw).hexdigest()}"\nbytes = {len(raw)}\n'
        f'\n[tokenizer]\nname = "{FEATURIZER}"\nversion = "1"\n\n[quantization]\nscheme = "none"\nbits = 32\n'
        f'\n[defaults]\ncontext_tokens = 512\nkv_cache_tokens = 512\nslots = 4\n'
        f'\n[head]\nfeaturizer = "{FEATURIZER}"\nfeatures = {params.features}\nlabels = {json.dumps(goldset.labels)}\n'
        f'confidence_floor = {params.confidence_floor}\ntemperature = {params.temperature}\n')
    manifest_path = out / f"{model_id}.model.toml"
    atomic_write(manifest_path, manifest_text.encode())
    head = Head.load(load_manifest(manifest_path))
    metrics = {}
    for split in sorted(goldset.splits):
        rows = goldset.splits[split]
        predicted = [head.classify(r["text"])["label"] for r in rows]
        metrics[split] = macro_f1([r["label"] for r in rows], predicted, goldset.labels)
    receipt = {
        "schema": RECEIPT, "model_id": model_id, "experimental": goldset.experimental,
        "goldset": {"dataset_id": goldset.document["dataset_id"], "sha256": goldset.sha256,
                    "splits": {name: entry["sha256"] for name, entry in sorted(goldset.document["splits"].items())}},
        "training_script_sha256": code_sha256(),
        "base_weight_sha256": base.weights[0].sha256 if base is not None else None,
        "hyperparameters": params.to_dict(), "seed": seed, "prng": "mt19937",
        "metrics": metrics,
        "adapter": {"path": weight_path.name, "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)},
        "manifest": {"path": manifest_path.name, "sha256": sha256_file(manifest_path)},
        "environment": {"python": platform.python_version(), "implementation": platform.python_implementation(),
                        "machine": platform.machine()},
        "tolerance": {"metrics_abs": TOLERANCE},
    }
    atomic_write(out / f"{model_id}.receipt.json", pretty(receipt))
    return receipt


def verify_receipt(path: Path) -> dict[str, Any]:
    """The receipt is closed and the adapter and manifest it names still have their digests."""
    receipt = json.loads(path.read_text())
    closed(receipt, "receipt_invalid", "receipt", {"schema", "model_id", "experimental", "goldset",
                                                   "training_script_sha256", "base_weight_sha256", "hyperparameters",
                                                   "seed", "prng", "metrics", "adapter", "manifest", "environment",
                                                   "tolerance"})
    require(receipt["schema"] == RECEIPT, "receipt_invalid", f"schema must be {RECEIPT}")
    for key in ("adapter", "manifest"):
        target = path.parent / receipt[key]["path"]
        require(target.is_file() and sha256_file(target) == receipt[key]["sha256"], "receipt_invalid",
                f"{key} digest differs")
    return dict(receipt)


def reproduce(receipt_path: Path, goldset: GoldSet, base: ModelManifest | None, workdir: Path) -> dict[str, Any]:
    """Retrain from the receipt's hyperparameters and seed, and report drift and metric deltas."""
    receipt = verify_receipt(receipt_path)
    drift = []
    if goldset.sha256 != receipt["goldset"]["sha256"]:
        drift.append("dataset_drift: goldset document differs")
    now = {name: entry["sha256"] for name, entry in goldset.document["splits"].items()}
    for name in sorted(set(now) | set(receipt["goldset"]["splits"])):
        if now.get(name) != receipt["goldset"]["splits"].get(name):
            drift.append(f"dataset_drift: split {name} differs")
    if code_sha256() != receipt["training_script_sha256"]:
        drift.append("code_drift: training code differs")
    if (base.weights[0].sha256 if base else None) != receipt["base_weight_sha256"]:
        drift.append("base_drift: base weights differ")
    again = train(goldset, workdir, receipt["model_id"], Hyperparameters(**receipt["hyperparameters"]),
                  receipt["seed"], base)
    deltas = {split: abs(again["metrics"].get(split, {}).get("macro_f1", math.nan) - values["macro_f1"])
              for split, values in receipt["metrics"].items()}
    within = all(d <= receipt["tolerance"]["metrics_abs"] for d in deltas.values())
    return {"reproduced": within and not drift, "drift": drift, "macro_f1_deltas": deltas,
            "adapter_identical": again["adapter"]["sha256"] == receipt["adapter"]["sha256"]}


def check_promotable(receipt: dict[str, Any]) -> None:
    """Production aliases never point at an adapter trained on an experimental gold set."""
    if receipt.get("experimental"):
        raise ContractError("experimental_not_promotable", f"{receipt.get('model_id')} was trained experimentally")
