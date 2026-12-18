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
