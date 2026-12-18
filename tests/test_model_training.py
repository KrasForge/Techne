"""MODEL-03: reproducible fine-tuning over Modulo/Noesis gold sets."""

import json

import pytest

from techne.cli import main
from techne.contract import ContractError
from techne.weights.daemon import Daemon, ModelPool
from techne.weights.manifest import load
from techne.weights.registry import Registry
from techne.weights.training import GoldSet, Hyperparameters, check_promotable, reproduce, train, verify_receipt

from goldset_fixtures import KEY, LABELS, rows, write_goldset
from model_fixtures import write_head

PARAMS = Hyperparameters(epochs=12, features=512)


def base_head(tmp_path):
    write_head(tmp_path / "base", "stance-base", "classifier", features=512, labels=tuple(LABELS), seed=5)
    return load(tmp_path / "base" / "stance-base.model.toml")


def test_a_signed_goldset_trains_an_adapter_with_a_verifiable_receipt_served_by_the_daemon(tmp_path):
    write_goldset(tmp_path / "gold")
    goldset = GoldSet.open(tmp_path / "gold", KEY)
    base = base_head(tmp_path)
    receipt = train(goldset, tmp_path / "out", "stance-ft-1", PARAMS, seed=42, base=base)
    assert verify_receipt(tmp_path / "out" / "stance-ft-1.receipt.json") == receipt
    assert receipt["goldset"]["sha256"] == goldset.sha256 and receipt["base_weight_sha256"] == base.weights[0].sha256
    assert set(receipt["goldset"]["splits"]) == {"train", "test"} and receipt["seed"] == 42
    assert receipt["metrics"]["test"]["macro_f1"] >= 0.9 and receipt["experimental"] is False
    check_promotable(receipt)
    # The adapter is a MODEL-02 classifier: the unified daemon serves it as-is.
    daemon = Daemon(ModelPool(Registry.open(tmp_path / "out")))
    reply = daemon.handle("classify", {"model": "stance-ft-1", "inputs": ["The auditor refutes the zoning claim"]})
    assert reply["results"][0]["label"] == "oppose"
    assert reply["results"][0]["weight_sha256"] == receipt["adapter"]["sha256"]
    (tmp_path / "out" / "stance-ft-1.f32").write_bytes(b"\0" * receipt["adapter"]["bytes"])
    with pytest.raises(ContractError) as caught:
        verify_receipt(tmp_path / "out" / "stance-ft-1.receipt.json")
    assert caught.value.code == "receipt_invalid"


def test_same_manifest_and_seed_reproduce_exactly_and_drift_is_flagged(tmp_path):
    write_goldset(tmp_path / "gold")
    base = base_head(tmp_path)
    train(GoldSet.open(tmp_path / "gold", KEY), tmp_path / "out", "stance-ft-1", PARAMS, seed=42, base=base)
    receipt = tmp_path / "out" / "stance-ft-1.receipt.json"
    report = reproduce(receipt, GoldSet.open(tmp_path / "gold", KEY), base, tmp_path / "again")
    assert report == {"reproduced": True, "drift": [], "adapter_identical": True,
                      "macro_f1_deltas": {"test": 0.0, "train": 0.0}}
    # A new export of the same dataset (one more adjudicated row, re-signed) is drift, not a silent retrain.
    write_goldset(tmp_path / "gold", train_rows=rows(1, 60, "tr") + rows(9, 1, "late"))
    drifted = reproduce(receipt, GoldSet.open(tmp_path / "gold", KEY), base, tmp_path / "drift")
    assert not drifted["reproduced"]
    assert "dataset_drift: split train differs" in drifted["drift"] and "dataset_drift: goldset document differs" in \
        drifted["drift"]


@pytest.mark.parametrize("kwargs", [dict(sources=("synthetic",)), dict(splits=("train",)), dict(overlap=True)])
def test_synthetic_only_or_unsplit_goldsets_are_refused_unless_experimental(tmp_path, kwargs):
    write_goldset(tmp_path / "gold", **kwargs)
    with pytest.raises(ContractError) as caught:
        GoldSet.open(tmp_path / "gold", KEY)
    assert caught.value.code == "invalid_goldset_provenance"
    write_goldset(tmp_path / "exp", experimental=True, **kwargs)
    goldset = GoldSet.open(tmp_path / "exp", KEY)
    receipt = train(goldset, tmp_path / "out", "stance-exp", PARAMS, seed=1)
    assert receipt["experimental"] is True and load(tmp_path / "out" / "stance-exp.model.toml").experimental
    with pytest.raises(ContractError) as caught:
        check_promotable(receipt)
    assert caught.value.code == "experimental_not_promotable"


def test_tampering_and_bad_signatures_fail_closed(tmp_path):
    write_goldset(tmp_path / "gold")
    path = tmp_path / "gold" / "train.jsonl"
    original = path.read_text()
    path.write_text(original.replace("confirms", "refutes", 1))
    with pytest.raises(ContractError) as caught:
        GoldSet.open(tmp_path / "gold", KEY)
    assert caught.value.code == "goldset_hash_mismatch"
    path.write_text(original)
    document = json.loads((tmp_path / "gold" / "goldset.json").read_text())
    document["agreement"]["value"] = 0.99
    (tmp_path / "gold" / "goldset.json").write_text(json.dumps(document))
    with pytest.raises(ContractError) as caught:
        GoldSet.open(tmp_path / "gold", KEY)
    assert caught.value.code == "goldset_signature_invalid"
    write_goldset(tmp_path / "rogue", key_id="someone-else")
    with pytest.raises(ContractError) as caught:
        GoldSet.open(tmp_path / "rogue", KEY)
    assert caught.value.code == "goldset_signature_invalid"


def test_cli_train_and_reproduce(tmp_path, monkeypatch, capsys):
    write_goldset(tmp_path / "gold")
    monkeypatch.setenv("TECHNE_GOLDSET_KEYS", json.dumps({k: v.decode() for k, v in KEY.items()}))
    assert main(["model", "train", "--goldset", str(tmp_path / "gold"), "--out", str(tmp_path / "out"),
                 "--model-id", "stance-cli", "--seed", "7", "--epochs", "8", "--features", "512"]) == 0
    assert json.loads(capsys.readouterr().out)["metrics"]["test"] >= 0.9
    assert main(["model", "reproduce", "--receipt", str(tmp_path / "out" / "stance-cli.receipt.json"),
                 "--goldset", str(tmp_path / "gold")]) == 0
