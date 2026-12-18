"""Offline promotion gate, calibration harness and named alias store (MODEL-04).

A candidate weight or adapter can take a named alias (say ``stance-prod``) only with a signed,
approved ``promotion-verdict.v1``. The gate runs the candidate, and the alias's current target as
the incumbent, against a frozen ``eval-suite.v1`` pinned by SHA-256 in the ``promotion-gate.v1``
config. It measures:

- macro-F1 overall, plus recall and F1 per slice. Every label is a ``label:<name>`` slice and items
  may add ``slices`` tags.
- expected calibration error (10 equal-width bins over the calibrated confidence of the forced
  argmax prediction).
- refusal precision: of the items the model abstained on, the share whose forced label would have
  been wrong. It is 1.0 when nothing was refused.
- p95 per-item latency in milliseconds, and resident memory in bytes.

It blocks the promotion with ``promotion_gate_failed`` when macro-F1, a slice's recall or refusal
precision regresses against the incumbent by more than its tolerance, or when ECE, p95 latency or
memory exceeds its ceiling. The failure lists every failing check with the slice, the metric, the
candidate and incumbent values and the limit. Citation faithfulness applies to generative models
and isn't measured for classifier heads.

The alias store flips a pointer atomically (``aliases.json`` is written to a temporary file and
renamed) and appends each move to ``aliases.log`` with its rollback target.
"""

import hashlib
import hmac
import json
import math
import time
from pathlib import Path
from typing import Any

from techne.contract import ContractError, atomic_write, canonical, closed, is_sha256, pretty, require, sha256_file
from techne.weights.heads import Head
from techne.weights.manifest import ModelManifest
from techne.weights.manifest import load as load_manifest
from techne.weights.registry import verify
from techne.weights.training import macro_f1

SUITE = "eval-suite.v1"
GATE = "promotion-gate.v1"
VERDICT = "promotion-verdict.v1"
FAILED = "promotion_gate_failed"
THRESHOLDS = {"macro_f1_regression_max": 0.01, "slice_recall_regression_max": 0.05,
              "refusal_precision_regression_max": 0.05, "ece_max": 0.2, "p95_latency_ms_max": 50.0,
              "memory_bytes_max": 64 * 1024 * 1024}


def load_suite(path: Path, expected_sha256: str) -> dict[str, Any]:
    raw = path.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == expected_sha256, "eval_suite_mismatch",
            f"{path.name} is not the frozen suite {expected_sha256}")
    suite = json.loads(raw)
    closed(suite, "invalid_eval_suite", "suite", {"schema", "suite_id", "labels", "items"})
    require(suite["schema"] == SUITE, "invalid_eval_suite", f"schema must be {SUITE}")
    ids = set()
    for item in suite["items"]:
        closed(item, "invalid_eval_suite", "item", {"item_id", "text", "label"}, {"slices"})
        require(item["label"] in suite["labels"] and item["item_id"] not in ids, "invalid_eval_suite", item["item_id"])
        ids.add(item["item_id"])
    return dict(suite)


def load_gate(path: Path) -> dict[str, Any]:
    gate = json.loads(path.read_text())
    closed(gate, "invalid_gate", "gate", {"schema", "alias", "suite", "suite_sha256", "thresholds"})
    require(gate["schema"] == GATE and is_sha256(gate["suite_sha256"]), "invalid_gate", "gate")
    closed(gate["thresholds"], "invalid_gate", "thresholds", (), THRESHOLDS)
    return dict(gate)


def evaluate(manifest: ModelManifest, suite: dict[str, Any]) -> dict[str, Any]:
    verify(manifest)
    head = Head.load(manifest)
    require(head.manifest.head.get("labels") == suite["labels"], "incompatible_candidate", "labels differ from suite")
    gold, forced, kept, confidences, correct, latencies = [], [], [], [], [], []
    refused_wrong = refused = 0
    for item in suite["items"]:
        started = time.perf_counter()
        result = head.classify(item["text"])
        latencies.append((time.perf_counter() - started) * 1000)
        logits = result["logits"]
        label = suite["labels"][max(range(len(logits)), key=lambda i: (logits[i], -i))]
        gold.append(item["label"])
        forced.append(label)
        kept.append(result["label"])
        confidences.append(result["calibrated_confidence"])
        correct.append(label == item["label"])
        if result["abstained"]:
            refused += 1
            refused_wrong += label != item["label"]
    overall = macro_f1(gold, kept, suite["labels"])
    slices: dict[str, list[int]] = {f"label:{label}": [] for label in suite["labels"]}
    for index, item in enumerate(suite["items"]):
        slices[f"label:{item['label']}"].append(index)
        for tag in item.get("slices", []):
            slices.setdefault(str(tag), []).append(index)
    per_slice = {}
    for name, members in sorted(slices.items()):
        hits = sum(kept[i] == gold[i] for i in members)
        per_slice[name] = {"n": len(members), "recall": hits / len(members) if members else 0.0}
    bins: list[list[int]] = [[] for _ in range(10)]
    for index, confidence in enumerate(confidences):
        bins[min(int(confidence * 10), 9)].append(index)
    ece = sum(len(b) / len(confidences) * abs(sum(correct[i] for i in b) / len(b) - sum(confidences[i] for i in b) / len(b))
              for b in bins if b)
    ordered = sorted(latencies)
    return {"model_id": manifest.model_id, "weight_sha256": manifest.weights[0].sha256,
            "macro_f1": overall["macro_f1"], "accuracy": overall["accuracy"], "slices": per_slice, "ece": ece,
            "refusal_rate": refused / len(gold), "refusal_precision": refused_wrong / refused if refused else 1.0,
            "p95_latency_ms": ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)], "memory_bytes": head.resident_bytes}


def failures(candidate: dict[str, Any], incumbent: dict[str, Any] | None, limits: dict[str, float]) -> list[dict[str, Any]]:
    found = []

    def fail(slice_: str, metric: str, value: float, baseline: float | None, limit: float) -> None:
        found.append({"slice": slice_, "metric": metric, "candidate": round(value, 6),
                      "incumbent": None if baseline is None else round(baseline, 6), "limit": limit})
    if candidate["ece"] > limits["ece_max"]:
        fail("overall", "ece", candidate["ece"], None, limits["ece_max"])
    if candidate["p95_latency_ms"] > limits["p95_latency_ms_max"]:
        fail("overall", "p95_latency_ms", candidate["p95_latency_ms"], None, limits["p95_latency_ms_max"])
    if candidate["memory_bytes"] > limits["memory_bytes_max"]:
        fail("overall", "memory_bytes", candidate["memory_bytes"], None, limits["memory_bytes_max"])
    if incumbent is not None:
        if candidate["macro_f1"] < incumbent["macro_f1"] - limits["macro_f1_regression_max"]:
            fail("overall", "macro_f1", candidate["macro_f1"], incumbent["macro_f1"], limits["macro_f1_regression_max"])
        if candidate["refusal_precision"] < incumbent["refusal_precision"] - limits["refusal_precision_regression_max"]:
            fail("overall", "refusal_precision", candidate["refusal_precision"], incumbent["refusal_precision"],
                 limits["refusal_precision_regression_max"])
        for name, values in candidate["slices"].items():
            baseline = incumbent["slices"].get(name)
            if baseline and values["recall"] < baseline["recall"] - limits["slice_recall_regression_max"]:
                fail(name, "recall", values["recall"], baseline["recall"], limits["slice_recall_regression_max"])
    return found


def _manifest_sha256(manifest: ModelManifest) -> str:
    return hashlib.sha256(canonical(manifest.to_dict())).hexdigest()


def sign(document: dict[str, Any], key: bytes) -> dict[str, Any]:
    body = {k: v for k, v in document.items() if k != "signature"}
    return {**body, "signature": hmac.new(key, canonical(body), hashlib.sha256).hexdigest()}


def gate(gate_path: Path, candidate: ModelManifest, incumbent: ModelManifest | None, key: bytes) -> dict[str, Any]:
    """Run the frozen suite and return a signed ``promotion-verdict.v1``, approved or not."""
    config = load_gate(gate_path)
    suite = load_suite(gate_path.parent / config["suite"], config["suite_sha256"])
    limits = {**THRESHOLDS, **config["thresholds"]}
    measured = evaluate(candidate, suite)
    baseline = evaluate(incumbent, suite) if incumbent is not None else None
    failing = failures(measured, baseline, limits)
    if candidate.experimental:
        failing.insert(0, {"slice": "overall", "metric": "experimental", "candidate": 1, "incumbent": None, "limit": 0})
    verdict = {"schema": VERDICT, "alias": config["alias"],
               "candidate": {"model_id": candidate.model_id, "manifest_sha256": _manifest_sha256(candidate),
                             "weight_sha256": candidate.weights[0].sha256},
               "incumbent": None if incumbent is None else {"model_id": incumbent.model_id,
                                                            "manifest_sha256": _manifest_sha256(incumbent),
                                                            "weight_sha256": incumbent.weights[0].sha256},
               "suite_sha256": config["suite_sha256"], "gate_sha256": sha256_file(gate_path),
               "metrics": {"candidate": _rounded(measured), "incumbent": _rounded(baseline) if baseline else None},
               "failures": failing, "approved": not failing}
    return sign(verdict, key)


def _rounded(metrics: dict[str, Any]) -> dict[str, Any]:
    # Six decimals: stable digests for the deterministic metrics (latency is measured, so it varies).
    rounded: dict[str, Any] = json.loads(json.dumps(metrics), parse_float=lambda v: round(float(v), 6))
    return rounded


class AliasStore:
    """Named alias pointers with an append-only move log. Moves only through an approved verdict."""

    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.pointers = root / "aliases.json"
        self.log = root / "aliases.log"

    def current(self) -> dict[str, Any]:
        return json.loads(self.pointers.read_text()) if self.pointers.exists() else {}

    def target(self, alias: str) -> ModelManifest | None:
        pointer = self.current().get(alias)
        return None if pointer is None else load_manifest(Path(pointer["manifest_path"]))

    def _flip(self, alias: str, pointer: dict[str, Any] | None, reason: dict[str, Any]) -> dict[str, Any]:
        pointers = self.current()
        previous = pointers.get(alias)
        entry = {"alias": alias, "from": previous, "to": pointer, "rollback_target": previous, **reason}
        with self.log.open("a") as handle:  # intent first, then the atomic pointer flip
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
        if pointer is None:
            pointers.pop(alias, None)
        else:
            pointers[alias] = pointer
        atomic_write(self.pointers, pretty(pointers))
        return entry

    def promote(self, alias: str, verdict: dict[str, Any], manifest_path: Path, key: bytes) -> dict[str, Any]:
        expected = sign(verdict, key)["signature"]
        if not hmac.compare_digest(expected, str(verdict.get("signature"))):
            raise ContractError(FAILED, "verdict signature invalid")
        if verdict.get("schema") != VERDICT or verdict.get("alias") != alias:
            raise ContractError(FAILED, f"verdict is not for alias {alias}")
        if not verdict.get("approved"):
            slices = ", ".join(f"{f['slice']}:{f['metric']}" for f in verdict.get("failures", []))
            raise ContractError(FAILED, f"verdict rejected the candidate ({slices})")
        manifest = load_manifest(manifest_path)
        verify(manifest)
        if manifest.experimental:
            raise ContractError(FAILED, "experimental_not_promotable")
        if _manifest_sha256(manifest) != verdict["candidate"]["manifest_sha256"]:
            raise ContractError(FAILED, "manifest differs from the gated candidate")
        current = self.target(alias)
        current_sha = None if current is None else _manifest_sha256(current)
        if current_sha != (verdict["incumbent"] or {}).get("manifest_sha256"):
            raise ContractError(FAILED, "stale verdict: the alias moved after gating")
        pointer = {"model_id": manifest.model_id, "manifest_path": str(manifest_path.resolve()),
                   "manifest_sha256": verdict["candidate"]["manifest_sha256"], "weight_sha256": manifest.weights[0].sha256}
        return self._flip(alias, pointer, {"verdict_sha256": hashlib.sha256(canonical(verdict)).hexdigest()})

    def rollback(self, alias: str) -> dict[str, Any]:
        """Move the alias back to the last move's rollback target (also logged)."""
        moves = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        last = next((m for m in reversed(moves) if m["alias"] == alias), None)
        if last is None:
            raise ContractError("nothing_to_roll_back", alias)
        return self._flip(alias, last["rollback_target"], {"rollback_of": last.get("verdict_sha256")})
