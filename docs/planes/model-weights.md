---
type: Plane
title: "Model weights: registry, serving, training and promotion"
description: "Pinned local weights, a chat server and a classifier daemon, reproducible training and the signed promotion gate."
tags: [models, weights, inference, promotion]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:35:58.704Z
sources:
  - id: openwiki-source-5ad9ac0557d5addbd191e07a
    resource: repo://src/techne/weights/heads.py
  - id: openwiki-source-d93b9078bdd87b3e70aa170d
    resource: repo://src/techne/weights/manifest.py
  - id: openwiki-source-44c66af3fe81b8785db8efc8
    resource: repo://src/techne/weights/promotion.py
  - id: openwiki-source-b672b4e5a5070cf798cd5515
    resource: repo://src/techne/weights/server.py
  - id: openwiki-source-cec6b18e673bb1904110fd11
    resource: repo://src/techne/weights/training.py
generated: { by: "claude-code", at: "2026-12-23T21:35:58.704Z" }
---

# Model weights: registry, serving, training and promotion

This plane handles models that run on your own machine. The common rule is that a model is its bytes: every file is pinned by SHA-256, and a result says which weights produced it.

## Registry

A `model-manifest.v1` lists each weight file with digest and size, together with the tokenizer version, quantisation and defaults. Paths are relative to the registry. URLs and paths that leave it are refused, and nothing is downloaded. `techne model check` reads every file and exits with 1 on a mismatch. An example is `examples/models/qwen3-8b.model.toml`.

## Serving chat models

`techne model serve` verifies the weights and offers an OpenAI-compatible endpoint, which a worker uses as an [`openai_chat` provider](../context/prompt-and-providers.md). It does not do the inference itself, except for the `reference` backend, a deterministic script for tests. `llama_cpp` and `vllm` forward to a server that you started on loopback with the verified file.

A client that disconnects frees its slot at once. This is what makes the harness's hard cancel effective for local models as well. A listener outside loopback needs a bearer token.

## Embeddings and classifiers

`techne model daemon` serves small models for embeddings and classification, over a UNIX socket or loopback HTTP with a token. Inference is pure Python and deterministic. Every result names the model and the weight digest.

The daemon does not guess. Below its confidence floor a classifier abstains and returns no label. If the weights are missing or wrong, the model is reported as degraded and all its items abstain. Callers must handle `abstained`.

`weights/clients.py` has the consumers. `ModuloSemanticSearch` marks stored vectors as stale after a model change, and `NoesisIngest` extracts claims, stances and frames.

## Training

`techne model train` fits a classifier head from a signed `goldset.v1`. The set is refused when:

- the signature or a digest is wrong;
- there are fewer than two annotators per item, or a label is not the majority's;
- the training and test splits overlap;
- it contains only synthetic data, unless it is flagged as experimental. Such models can never be promoted.

The `training-receipt.v1` records data, code, base weights, parameters and seed. `techne model reproduce` trains again from it, and says whether the data, the code or the base has drifted.

## Promotion

Production uses *aliases*, not model names. An alias moves only through the gate:

1. `techne model gate` compares the candidate with the current target on a frozen evaluation suite. It measures macro-F1, recall per slice, calibration error, refusal precision, latency and memory, and writes a signed verdict.
2. `techne model promote` accepts an approved verdict for exactly this manifest and alias, and only if the alias still points to the model that was compared.
3. `techne model rollback` returns to the previous target from the log.

A regression in a single slice blocks the promotion, even if the average improves. Latency and memory depend on the machine, so run the gate on hardware like the target's.

Tests: `tests/test_model_registry.py`, `test_model_daemon.py`, `test_model_training.py` and `test_model_promotion.py`.
