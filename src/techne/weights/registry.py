"""Content-addressed weight registry: verify every pinned digest before anything is served.

Verification streams each weight file through SHA-256 and compares it with the manifest. A missing
file is ``model_unavailable`` and a size or digest difference is ``weight_hash_mismatch``. The
report lists every file with its expected and actual digest, so a single corrupted byte is visible
exactly. The registry never downloads anything.
"""

from dataclasses import dataclass
from pathlib import Path

from techne.contract import ContractError, sha256_file
from techne.weights.manifest import ModelManifest, load

MANIFEST_SUFFIXES = (".model.toml", ".model.json")


@dataclass(frozen=True)
class WeightCheck:
    path: str
    expected_sha256: str
    actual_sha256: str | None
    expected_bytes: int
    actual_bytes: int | None

    @property
    def ok(self) -> bool:
        return self.actual_sha256 == self.expected_sha256 and self.actual_bytes == self.expected_bytes

    @property
    def code(self) -> str | None:
        if self.actual_sha256 is None:
            return "model_unavailable"
        return None if self.ok else "weight_hash_mismatch"

    def describe(self) -> str:
        if self.ok:
            return f"ok {self.path} sha256={self.expected_sha256}"
        if self.actual_sha256 is None:
            return f"model_unavailable {self.path}: file missing (expected sha256={self.expected_sha256})"
        return (f"weight_hash_mismatch {self.path}:\n  expected sha256={self.expected_sha256} bytes={self.expected_bytes}"
                f"\n  actual   sha256={self.actual_sha256} bytes={self.actual_bytes}")


def check_weights(manifest: ModelManifest) -> list[WeightCheck]:
    results = []
    for weight in manifest.weights:
        path = manifest.weight_path(weight)
        if not path.is_file() or path.is_symlink() and not path.resolve().is_relative_to(manifest.root):
            results.append(WeightCheck(weight.path, weight.sha256, None, weight.bytes, None))
            continue
        results.append(WeightCheck(weight.path, weight.sha256, sha256_file(path), weight.bytes, path.stat().st_size))
    return results


def verify(manifest: ModelManifest) -> None:
    """Raise the first failure's code with the full digest report as detail."""
    checks = check_weights(manifest)
    failed = [c for c in checks if not c.ok]
    if failed:
        raise ContractError(failed[0].code or "weight_hash_mismatch", "\n".join(c.describe() for c in failed))


class Registry:
    """Every ``*.model.toml`` / ``*.model.json`` manifest in a directory, keyed by ``model_id``."""

    def __init__(self, manifests: dict[str, ModelManifest]):
        self.manifests = manifests

    @classmethod
    def open(cls, root: Path) -> "Registry":
        manifests: dict[str, ModelManifest] = {}
        for path in sorted(root.iterdir()):
            if path.name.endswith(MANIFEST_SUFFIXES):
                manifest = load(path)
                if manifest.model_id in manifests:
                    raise ContractError("invalid_model_manifest", f"duplicate model_id {manifest.model_id}")
                manifests[manifest.model_id] = manifest
        return cls(manifests)

    def get(self, model_id: str) -> ModelManifest:
        manifest = self.manifests.get(model_id)
        if manifest is None:
            raise ContractError("model_unavailable", f"no manifest for {model_id}")
        return manifest

    def verified(self, model_id: str) -> ModelManifest:
        manifest = self.get(model_id)
        verify(manifest)
        return manifest
