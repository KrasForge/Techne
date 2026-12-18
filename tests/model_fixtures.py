"""Write pinned reference-backend models (MODEL-01) for tests."""

import hashlib
import json


def write_model(root, model_id="ref-chat", script=(), *, delay_ms=0, slots=2, kv=65536, task="chat",
                weights_bytes=None, extra=""):
    root.mkdir(parents=True, exist_ok=True)
    weight = root / f"{model_id}.weights.jsonl"
    raw = weights_bytes if weights_bytes is not None else "".join(json.dumps(s) + "\n" for s in script).encode()
    weight.write_bytes(raw)
    manifest = root / f"{model_id}.model.toml"
    manifest.write_text(f'''schema = "model-manifest.v1"
model_id = "{model_id}"
task = "{task}"
backend = "reference"
{extra}
[[weights]]
path = "{weight.name}"
sha256 = "{hashlib.sha256(raw).hexdigest()}"
bytes = {len(raw)}

[tokenizer]
name = "bytes4"
version = "1"

[quantization]
scheme = "none"
bits = 32

[defaults]
context_tokens = 32768
kv_cache_tokens = {kv}
slots = {slots}

[backend_options]
token_delay_ms = {delay_ms}
''')
    return manifest, weight


def write_head(root, model_id, task, *, features=512, dims=16, labels=(), keywords=None, seed=7, floor=0.5,
               temperature=1.0, weight_name=None):
    """A pinned embedding/classifier head (MODEL-02). Classifier weights put +3 on each keyword's
    unigram feature for its label, plus small seeded noise."""
    import random
    import struct

    from techne.weights.heads import features as featurize

    rng = random.Random(seed)
    root.mkdir(parents=True, exist_ok=True)
    if task == "embedding":
        rows = [[rng.gauss(0, 1) for _ in range(dims)] for _ in range(features)]
        head = f'featurizer = "hashed-ngram-v1"\nfeatures = {features}\ndimensions = {dims}\n'
    else:
        rows = [[rng.gauss(0, 0.01) for _ in labels] for _ in range(features + 1)]
        for column, label in enumerate(labels):
            for word in (keywords or {}).get(label, []):
                rows[featurize(word, features)[0]][column] += 3.0
        head = (f'featurizer = "hashed-ngram-v1"\nfeatures = {features}\nlabels = {json.dumps(list(labels))}\n'
                f'confidence_floor = {floor}\ntemperature = {temperature}\n')
    raw = b"".join(struct.pack(f"<{len(r)}f", *r) for r in rows)
    weight = root / (weight_name or f"{model_id}.f32")
    weight.write_bytes(raw)
    (root / f"{model_id}.model.toml").write_text(f'''schema = "model-manifest.v1"
model_id = "{model_id}"
task = "{task}"
backend = "reference"

[[weights]]
path = "{weight.name}"
sha256 = "{hashlib.sha256(raw).hexdigest()}"
bytes = {len(raw)}

[tokenizer]
name = "hashed-ngram-v1"
version = "1"

[quantization]
scheme = "none"
bits = 32

[defaults]
context_tokens = 512
kv_cache_tokens = 512
slots = 4

[head]
{head}''')
    return weight
