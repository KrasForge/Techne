"""Build signed goldset.v1 fixtures (MODEL-03)."""

import hashlib
import json
import random

from techne.weights.training import agreement, sign

KEY = {"modulo-reviewer-2026": b"fixture-signing-key"}
LABELS = ["support", "oppose", "neutral"]
CUES = {"support": ["confirms", "supports", "backs", "corroborates"],
        "oppose": ["refutes", "contradicts", "rejects", "disputes"],
        "neutral": ["mentions", "notes", "describes", "lists"]}
TOPICS = ["the tariff study", "the vaccine trial", "the housing report", "the climate audit", "the labor survey",
          "the court ruling", "the budget memo", "the energy review", "the water analysis", "the census update"]


def rows(seed, count, prefix):
    rng = random.Random(seed)
    out = []
    for i in range(count):
        label = LABELS[i % 3]
        text = f"{rng.choice(['Researchers', 'Officials', 'An editor', 'The panel'])} {rng.choice(CUES[label])} " \
               f"{TOPICS[i % len(TOPICS)]} item {prefix}{i}"
        votes = [label, label, label if i % 4 else LABELS[(i + 1) % 3]]
        out.append({"item_id": f"{prefix}{i}", "text": text, "label": label,
                    "annotations": [{"annotator": f"a{k}", "label": v} for k, v in enumerate(votes)]})
    return out


def write_goldset(root, *, sources=("modulo_reviewer_inbox", "noesis_claim_ledger"), splits=("train", "test"),
                  experimental=False, train_rows=None, overlap=False, key_id="modulo-reviewer-2026"):
    root.mkdir(parents=True, exist_ok=True)
    data = {"train": train_rows or rows(1, 60, "tr"), "test": rows(2, 30, "te")}
    if overlap:
        data["test"] = data["test"][:-1] + [data["train"][0]]
    entries = {}
    for name in splits:
        raw = "".join(json.dumps(r, sort_keys=True) + "\n" for r in data[name]).encode()
        (root / f"{name}.jsonl").write_bytes(raw)
        entries[name] = {"path": f"{name}.jsonl", "sha256": hashlib.sha256(raw).hexdigest(), "rows": len(data[name])}
    everything = [r for name in splits for r in data[name]]
    document = {"schema": "goldset.v1", "dataset_id": "stance-gold-2026-12", "labels": LABELS,
                "annotators": {"pool": ["a0", "a1", "a2"], "min_per_item": 3},
                "agreement": {"metric": "fleiss_kappa", "value": agreement(everything, "fleiss_kappa", LABELS)},
                "splits": entries, "provenance": [{"kind": k, "export_id": f"{k}-0001"} for k in sources]}
    if experimental:
        document["experimental"] = True
    signed = sign(document, key_id, KEY.get(key_id, b"unknown"))
    (root / "goldset.json").write_text(json.dumps(signed, indent=2, sort_keys=True))
    return signed
