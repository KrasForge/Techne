"""Read-only procedural playbooks pinned by content hash (HARNESS-06).

The worker loads each configured playbook once and checks it against its pinned SHA-256. A process
asks for playbooks by hash (``metadata.harness.playbooks = ["sha256:<hex>", ...]``); they join the
frozen head on turn 1, in the order given, so ``prefix_sha256`` stays the same for the whole run.
A playbook attached mid-run goes to the transcript tail instead. An unknown or unpinned hash fails
closed with ``playbook_not_verified`` before turn 1.
"""

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HASH = re.compile(r"sha256:([0-9a-f]{64})")
NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")
MAX_BYTES = 64 * 1024


class PlaybookError(ValueError):
    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass(frozen=True)
class Playbook:
    name: str
    version: str
    sha256: str
    text: str

    @property
    def ref(self) -> str:
        return f"sha256:{self.sha256}"

    def head_section(self) -> str:
        return f"## Playbook {self.name} v{self.version} ({self.ref})\n{self.text}"

    def attachment(self) -> dict[str, Any]:
        return {"playbook": {"name": self.name, "version": self.version, "sha256": self.sha256, "text": self.text}}


@dataclass(frozen=True)
class PlaybookEntry:
    """One ``[playbooks.<name>]`` configuration entry: a file and the digest it must have."""

    name: str
    path: Path
    sha256: str
    version: str = "1"


class PlaybookLibrary:
    def __init__(self, playbooks: Iterable[Playbook] = ()):
        self.pinned = {p.sha256: p for p in playbooks}

    @classmethod
    def load(cls, entries: Iterable[PlaybookEntry]) -> "PlaybookLibrary":
        """Read and verify every configured playbook; any mismatch refuses the whole library."""
        loaded = []
        for entry in entries:
            if not NAME.fullmatch(entry.name) or not re.fullmatch(r"[0-9a-f]{64}", entry.sha256):
                raise PlaybookError("playbook_not_verified", f"{entry.name}: invalid pin")
            try:
                raw = entry.path.read_bytes()
            except OSError:
                raise PlaybookError("playbook_not_verified", f"{entry.name}: unreadable") from None
            digest = hashlib.sha256(raw).hexdigest()
            if digest != entry.sha256:
                raise PlaybookError("playbook_not_verified", f"{entry.name}: expected {entry.sha256}, got {digest}")
            if len(raw) > MAX_BYTES:
                raise PlaybookError("playbook_not_verified", f"{entry.name}: larger than {MAX_BYTES} bytes")
            try:
                text = raw.decode()
            except UnicodeDecodeError:
                raise PlaybookError("playbook_not_verified", f"{entry.name}: not UTF-8") from None
            loaded.append(Playbook(entry.name, entry.version, digest, text))
        return cls(loaded)

    def resolve(self, refs: Any) -> tuple[Playbook, ...]:
        if refs is None:
            return ()
        if not isinstance(refs, list) or len(refs) > 16:
            raise PlaybookError("playbook_not_verified", "playbooks must be a list of sha256 references")
        resolved = []
        for ref in refs:
            match = HASH.fullmatch(ref) if isinstance(ref, str) else None
            if match is None or match.group(1) not in self.pinned:
                raise PlaybookError("playbook_not_verified", str(ref)[:80])
            resolved.append(self.pinned[match.group(1)])
        if len({p.sha256 for p in resolved}) != len(resolved):
            raise PlaybookError("playbook_not_verified", "duplicate playbook")
        return tuple(resolved)


def compose(system: str, playbooks: tuple[Playbook, ...]) -> str:
    """The frozen system constitution with the run's playbooks appended in request order."""
    if not playbooks:
        return system
    return "\n\n".join([system, "# Playbooks (read-only, pinned by content hash)",
                        *(p.head_section() for p in playbooks)])
