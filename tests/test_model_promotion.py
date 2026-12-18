"""MODEL-04: offline promotion gate and calibration harness."""

import hashlib
import json

import pytest

from techne.contract import ContractError
from techne.weights.manifest import load
from techne.weights.promotion import AliasStore, gate
from techne.weights.training import GoldSet, Hyperparameters, train

from goldset_fixtures import FRAME_CUES, FRAME_LABELS, KEY, rows, write_goldset
from model_fixtures import write_head

GATE_KEY = b"promotion-gate-key"
PARAMS = Hyperparameters(epochs=12, features=512)


def frame_model(tmp_path, name, seed, drop=None):
    gold = tmp_path / f"gold-{name}"
    write_goldset(gold, labels=FRAME_LABELS,
                  train_rows=rows(1, 60, "tr", FRAME_LABELS, FRAME_CUES, drop=drop),
                  test_rows=rows(2, 30, "te", FRAME_LABELS, FRAME_CUES, drop=drop))
    train(GoldSet.open(gold, KEY), tmp_path / "models", name, PARAMS, seed=seed)
    return tmp_path / "models" / f"{name}.model.toml"


def gate_file(tmp_path):
    items = [{"item_id": r["item_id"], "text": r["text"], "label": r["label"],
              "slices": ["source:newswire" if i % 2 else "source:transcripts"]}
             for i, r in enumerate(rows(3, 45, "ev", FRAME_LABELS, FRAME_CUES))]
    raw = json.dumps({"schema": "eval-suite.v1", "suite_id": "frame-heldout-2026-12", "labels": FRAME_LABELS,
                      "items": items}, sort_keys=True).encode()
    (tmp_path / "frame-suite.json").write_bytes(raw)
    path = tmp_path / "frame-gate.json"
    path.write_text(json.dumps({"schema": "promotion-gate.v1", "alias": "frame-prod", "suite": "frame-suite.json",
                                "suite_sha256": hashlib.sha256(raw).hexdigest(),
                                # 15 items per label slice: one item is 0.067, so tolerate exactly one.
                                "thresholds": {"ece_max": 0.35, "slice_recall_regression_max": 0.07}}))
    return path


def with_incumbent(tmp_path):
    config = gate_file(tmp_path)
    store = AliasStore(tmp_path / "aliases")
    incumbent = frame_model(tmp_path, "frame-v1", seed=1)
    first = gate(config, load(incumbent), None, GATE_KEY)
    assert first["approved"] and first["incumbent"] is None
    store.promote("frame-prod", first, incumbent, GATE_KEY)
    return config, store, incumbent


def test_a_sabotaged_candidate_is_rejected_with_the_exact_failing_slices(tmp_path):
    config, store, incumbent = with_incumbent(tmp_path)
    write_head(tmp_path / "models", "frame-random", "classifier", features=512, labels=tuple(FRAME_LABELS), seed=99)
    random_weights = tmp_path / "models" / "frame-random.model.toml"
    verdict = gate(config, load(random_weights), store.target("frame-prod"), GATE_KEY)
    assert verdict["approved"] is False
    assert {"overall:macro_f1"} <= {f"{f['slice']}:{f['metric']}" for f in verdict["failures"]}
    with pytest.raises(ContractError) as caught:
        store.promote("frame-prod", verdict, random_weights, GATE_KEY)
    assert caught.value.code == "promotion_gate_failed" and "overall:macro_f1" in caught.value.detail

    dropped = frame_model(tmp_path, "frame-no-health", seed=2, drop="health")
    verdict = gate(config, load(dropped), store.target("frame-prod"), GATE_KEY)
    recall = [f for f in verdict["failures"] if f["metric"] == "recall" and f["slice"].startswith("label:")]
    assert [f["slice"] for f in recall] == ["label:health"]                    # exactly the sabotaged class
    mixed = {f["slice"] for f in verdict["failures"] if f["slice"].startswith("source:")}
    assert mixed <= {"source:newswire", "source:transcripts"}                  # slices that contain health items
    assert recall[0]["candidate"] == 0.0 and recall[0]["incumbent"] >= 0.9
    assert verdict["metrics"]["candidate"]["slices"]["label:economic"]["recall"] >= 0.9
    with pytest.raises(ContractError) as caught:
        store.promote("frame-prod", verdict, dropped, GATE_KEY)
    assert "label:health:recall" in caught.value.detail
    assert store.current()["frame-prod"]["model_id"] == "frame-v1"            # the alias never moved


def test_an_approved_candidate_flips_the_pointer_atomically_and_logs_a_rollback_target(tmp_path):
    config, store, incumbent = with_incumbent(tmp_path)
    before = store.current()["frame-prod"]
    candidate = frame_model(tmp_path, "frame-v2", seed=7)
    verdict = gate(config, load(candidate), store.target("frame-prod"), GATE_KEY)
    assert verdict["approved"], verdict["failures"]
    assert verdict["incumbent"]["model_id"] == "frame-v1" and verdict["metrics"]["candidate"]["ece"] <= 0.35
    entry = store.promote("frame-prod", verdict, candidate, GATE_KEY)
    assert store.current()["frame-prod"]["model_id"] == "frame-v2"
    assert entry["rollback_target"] == before and entry["to"]["weight_sha256"] == load(candidate).weights[0].sha256
    assert not list(store.root.glob(".aliases.json.*"))                          # no temporary file left behind
    log = [json.loads(line) for line in store.log.read_text().splitlines()]
    assert [m["to"]["model_id"] for m in log] == ["frame-v1", "frame-v2"]
    store.rollback("frame-prod")
    assert store.current()["frame-prod"] == before

    # A verdict gated against frame-v1 is valid while the alias points at frame-v1, and stale once it moved.
    stale = gate(config, load(candidate), load(incumbent), GATE_KEY)
    store.promote("frame-prod", stale, candidate, GATE_KEY)
    with pytest.raises(ContractError) as caught:
        store.promote("frame-prod", stale, candidate, GATE_KEY)
    assert "stale verdict" in caught.value.detail


def test_forged_or_mismatched_verdicts_and_experimental_adapters_are_refused(tmp_path):
    config, store, incumbent = with_incumbent(tmp_path)
    write_head(tmp_path / "models", "frame-rnd", "classifier", features=512, labels=tuple(FRAME_LABELS), seed=5)
    random_weights = tmp_path / "models" / "frame-rnd.model.toml"
    verdict = gate(config, load(random_weights), store.target("frame-prod"), GATE_KEY)
    forged = {**verdict, "approved": True, "failures": []}
    with pytest.raises(ContractError) as caught:
        store.promote("frame-prod", forged, random_weights, GATE_KEY)
    assert "signature" in caught.value.detail
    good = frame_model(tmp_path, "frame-v3", seed=3)
    approved = gate(config, load(good), store.target("frame-prod"), GATE_KEY)
    with pytest.raises(ContractError) as caught:
        store.promote("frame-prod", approved, random_weights, GATE_KEY)     # not the manifest that was gated
    assert "differs from the gated candidate" in caught.value.detail
    with pytest.raises(ContractError):
        store.promote("stance-prod", approved, good, GATE_KEY)

    write_goldset(tmp_path / "exp", labels=FRAME_LABELS, experimental=True, sources=("synthetic",),
                  train_rows=rows(1, 60, "tr", FRAME_LABELS, FRAME_CUES), test_rows=rows(2, 30, "te", FRAME_LABELS, FRAME_CUES))
    train(GoldSet.open(tmp_path / "exp", KEY), tmp_path / "models", "frame-exp", PARAMS, seed=1)
    experimental = tmp_path / "models" / "frame-exp.model.toml"
    verdict = gate(config, load(experimental), store.target("frame-prod"), GATE_KEY)
    assert verdict["approved"] is False and verdict["failures"][0]["metric"] == "experimental"
