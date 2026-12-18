"""``model-manifest.v1``: a closed TOML/JSON schema pinning everything a local model needs.

Every weight file is pinned by exact SHA-256 and byte size, with its tokenizer version,
quantization spec and default context/KV-cache settings. Paths are local and relative to the
manifest's directory. A URL, an absolute path or a path that escapes the directory is refused, so
nothing is ever fetched at runtime.
"""

import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from techne.contract import ContractError, closed, is_sha256, require

SCHEMA = "model-manifest.v1"
TASKS = ("chat", "embedding", "classifier")
BACKENDS = ("reference", "llama_cpp", "vllm", "onnx")
QUANTIZATION = ("none", "fp16", "bf16", "int8", "q8_0", "q6_k", "q5_k_m", "q4_k_m", "q4_0", "awq", "gptq")
CODE = "invalid_model_manifest"
# Closed too: an unknown option (say ``auto_download``) is a schema error, not something to ignore.
BACKEND_OPTIONS = ("token_delay_ms", "upstream", "n_gpu_layers", "threads", "seed")


@dataclass(frozen=True)
class WeightFile:
    path: str
    sha256: str
    bytes: int


@dataclass(frozen=True)
class ModelManifest:
    model_id: str
    task: str
    backend: str
    weights: tuple[WeightFile, ...]
    tokenizer: dict[str, str]
    quantization: dict[str, Any]
    defaults: dict[str, int]
    root: Path
    backend_options: dict[str, Any] = field(default_factory=dict)
    head: dict[str, Any] = field(default_factory=dict)
    experimental: bool = False
    source_sha256: str = ""

    def weight_path(self, weight: WeightFile) -> Path:
        return self.root / weight.path

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema": SCHEMA, "model_id": self.model_id, "task": self.task, "backend": self.backend,
            "weights": [{"path": w.path, "sha256": w.sha256, "bytes": w.bytes} for w in self.weights],
            "tokenizer": dict(self.tokenizer), "quantization": dict(self.quantization), "defaults": dict(self.defaults)}
        if self.backend_options:
            data["backend_options"] = dict(self.backend_options)
        if self.head:
            data["head"] = dict(self.head)
        if self.experimental:
            data["experimental"] = True
        return data


def _local_path(raw: Any, where: str) -> str:
    require(isinstance(raw, str) and raw != "", CODE, f"{where}: path required")
    require("://" not in raw, "model_unavailable", f"{where}: {raw} is remote; weights are never downloaded")
    parsed = PurePosixPath(raw)
    require(not parsed.is_absolute() and ".." not in parsed.parts and str(parsed) == raw, CODE,
            f"{where}: {raw} must be a normalized path relative to the manifest")
    return str(raw)


def parse(data: Any, root: Path, source_sha256: str = "") -> ModelManifest:
    closed(data, CODE, "manifest", {"schema", "model_id", "task", "backend", "weights", "tokenizer", "quantization",
                                    "defaults"}, {"backend_options", "head", "experimental"})
    require(data["schema"] == SCHEMA, CODE, f"schema must be {SCHEMA}")
    require(isinstance(data["model_id"], str) and 0 < len(data["model_id"]) <= 128
            and all(c.isalnum() or c in "._-" for c in data["model_id"]), CODE, "model_id")
    require(data["task"] in TASKS, CODE, f"task must be one of {TASKS}")
    require(data["backend"] in BACKENDS, CODE, f"backend must be one of {BACKENDS}")
    require(isinstance(data["weights"], list) and len(data["weights"]) > 0, CODE, "at least one weight file")
    weights = []
    for index, entry in enumerate(data["weights"]):
        closed(entry, CODE, f"weights[{index}]", {"path", "sha256", "bytes"})
        require(is_sha256(entry["sha256"]), CODE, f"weights[{index}].sha256")
        require(type(entry["bytes"]) is int and entry["bytes"] >= 0, CODE, f"weights[{index}].bytes")
        weights.append(WeightFile(_local_path(entry["path"], f"weights[{index}]"), entry["sha256"], entry["bytes"]))
    require(len({w.path for w in weights}) == len(weights), CODE, "duplicate weight path")
    tokenizer = closed(data["tokenizer"], CODE, "tokenizer", {"name", "version"}, {"sha256"})
    require(all(isinstance(v, str) and v for v in tokenizer.values()), CODE, "tokenizer fields must be strings")
    require("sha256" not in tokenizer or is_sha256(tokenizer["sha256"]), CODE, "tokenizer.sha256")
    quantization = closed(data["quantization"], CODE, "quantization", {"scheme", "bits"})
    require(quantization["scheme"] in QUANTIZATION, CODE, f"quantization.scheme must be one of {QUANTIZATION}")
    require(type(quantization["bits"]) is int and quantization["bits"] in (2, 3, 4, 5, 6, 8, 16, 32), CODE,
            "quantization.bits")
    defaults = closed(data["defaults"], CODE, "defaults", {"context_tokens", "kv_cache_tokens", "slots"})
    require(all(type(v) is int and v > 0 for v in defaults.values()), CODE, "defaults must be positive integers")
    require(defaults["kv_cache_tokens"] >= defaults["context_tokens"] or defaults["slots"] > 1, CODE,
            "kv_cache_tokens below context_tokens")
    options = closed(data.get("backend_options", {}), CODE, "backend_options", (), BACKEND_OPTIONS)
    for key, value in options.items():
        if isinstance(value, str) and "://" in value and key != "upstream":
            raise ContractError("model_unavailable", f"backend_options.{key} is remote")
    head = data.get("head", {})
    require(isinstance(head, dict), CODE, "head")
    from techne.weights.heads import validate_head  # the [head] table is closed per task (MODEL-02)

    validate_head(data["task"], head)
    require(data.get("experimental", False) in (True, False), CODE, "experimental")
    return ModelManifest(data["model_id"], data["task"], data["backend"], tuple(weights), dict(tokenizer),
                         dict(quantization), dict(defaults), root.resolve(), dict(options), dict(head),
                         data.get("experimental", False), source_sha256)


def load(path: Path) -> ModelManifest:
    import hashlib

    raw = path.read_bytes()
    try:
        data = tomllib.loads(raw.decode()) if path.suffix == ".toml" else json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ContractError(CODE, f"{path.name}: {exc}") from None
    return parse(data, path.parent, hashlib.sha256(raw).hexdigest())
