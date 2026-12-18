"""Shared closed-contract helpers: canonical bytes, digests, strict object shapes, write-once files."""

import hashlib
import json
import os
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any


class ContractError(ValueError):
    """A fail-closed contract violation. ``code`` is the stable machine-readable reason."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def canonical(value: Any) -> bytes:
    """One byte representation per value: sorted keys, no whitespace, UTF-8, no NaN."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def pretty(value: Any) -> bytes:
    """Canonical human-readable form: sorted keys, two-space indent, trailing newline."""
    return (json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(chunk):
            digest.update(block)
    return digest.hexdigest()


def is_sha256(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def closed(value: Any, code: str, where: str, required: Iterable[str], optional: Iterable[str] = ()) -> dict[str, Any]:
    """``value`` must be an object with every required key and nothing beyond required + optional."""
    required, optional = set(required), set(optional)
    if not isinstance(value, dict):
        raise ContractError(code, f"{where}: object required")
    missing = required - set(value)
    if missing:
        raise ContractError(code, f"{where}: missing {sorted(missing)}")
    unknown = set(value) - required - optional
    if unknown:
        raise ContractError(code, f"{where}: unknown field(s) {sorted(unknown)}")
    return value


def require(condition: bool, code: str, detail: str = "") -> None:
    if not condition:
        raise ContractError(code, detail)


def atomic_write(path: Path, data: bytes) -> None:
    """Replace ``path`` atomically: write a temporary file in the same directory, fsync, rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def write_once(path: Path, data: bytes, code: str = "write_once_violation") -> bool:
    """Create ``path`` with ``data`` unless it exists. Existing identical bytes are fine (returns
    False); different bytes never overwrite (``code``). The file appears complete or not at all."""
    if path.exists():
        if path.read_bytes() != data:
            raise ContractError(code, str(path))
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)  # fails if another writer won: never an overwrite
        except FileExistsError:
            if path.read_bytes() != data:
                raise ContractError(code, str(path)) from None
            return False
    finally:
        Path(temporary).unlink(missing_ok=True)
    return True
