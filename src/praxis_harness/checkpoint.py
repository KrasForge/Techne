"""Turn-boundary checkpoints and the steering inbox, persisted in the worker's Praxis store.

A checkpoint is taken between turns, when every tool call of the last turn has a result. It
records the frozen head digest, the provider-neutral transcript, the workspace tree digest and the
steering cursor. A resumed run must reproduce the head and the workspace exactly; anything else
fails closed with ``checkpoint_integrity_failed`` before any model request.

Steering messages are journaled per process and drained into the transcript tail at the next
turn boundary, so they never change bytes the provider has already cached.
"""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from praxis.storage.sqlite import SQLiteStore

from praxis_harness.prefix import canonical

SCHEMA = "techne.checkpoint"
FIELDS = frozenset({"schema", "schema_version", "process_id", "turn", "prefix_sha256", "messages",
                    "transcript_sha256", "workspace_sha256", "steer_seq", "pending_tool_calls"})
MAX_STEER_CHARS = 8000


class CheckpointError(ValueError):
    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def head_digest(system: str, tools: list[dict[str, Any]]) -> str:
    """Provider-neutral digest of the frozen head: system constitution plus fixed tool schemas."""
    return hashlib.sha256(canonical({"system": system, "tools": tools})).hexdigest()


def transcript_digest(messages: list[dict[str, Any]]) -> str:
    return hashlib.sha256(canonical(messages)).hexdigest()


def workspace_digest(root: Path) -> str:
    """Digest over every regular file's relative path and content. Symlinks are refused."""
    root = root.resolve()
    entries = []
    for item in sorted(root.rglob("*")):
        if item.is_symlink():
            raise CheckpointError("checkpoint_integrity_failed", "workspace_symlink")
        if item.is_file():
            entries.append([item.relative_to(root).as_posix(), hashlib.sha256(item.read_bytes()).hexdigest()])
    return hashlib.sha256(canonical(entries)).hexdigest()


@dataclass(frozen=True)
class RunSnapshot:
    process_id: str
    turn: int
    prefix_sha256: str
    messages: tuple[dict[str, Any], ...]
    workspace_sha256: str
    steer_seq: int = 0

    @property
    def transcript_sha256(self) -> str:
        return transcript_digest(list(self.messages))

    def to_bytes(self) -> bytes:
        return canonical({"schema": SCHEMA, "schema_version": 1, "process_id": self.process_id, "turn": self.turn,
                          "prefix_sha256": self.prefix_sha256, "messages": list(self.messages),
                          "transcript_sha256": self.transcript_sha256, "workspace_sha256": self.workspace_sha256,
                          "steer_seq": self.steer_seq, "pending_tool_calls": []})

    @classmethod
    def from_bytes(cls, raw: bytes) -> "RunSnapshot":
        """Closed parse: unknown fields, a wrong schema or a transcript digest mismatch fail closed."""
        try:
            data = json.loads(raw)
        except ValueError:
            raise CheckpointError("checkpoint_integrity_failed", "not_json") from None
        if not isinstance(data, dict) or set(data) != FIELDS or data["schema"] != SCHEMA \
                or data["schema_version"] != 1:
            raise CheckpointError("checkpoint_integrity_failed", "schema")
        if type(data["turn"]) is not int or data["turn"] < 0 or type(data["steer_seq"]) is not int \
                or not isinstance(data["messages"], list) or data["pending_tool_calls"] != []:
            raise CheckpointError("checkpoint_integrity_failed", "fields")
        snapshot = cls(data["process_id"], data["turn"], data["prefix_sha256"], tuple(data["messages"]),
                       data["workspace_sha256"], data["steer_seq"])
        if snapshot.transcript_sha256 != data["transcript_sha256"]:
            raise CheckpointError("checkpoint_integrity_failed", "transcript")
        if snapshot.to_bytes() != canonical(data):
            raise CheckpointError("checkpoint_integrity_failed", "not_canonical")
        return snapshot

    def verify(self, prefix_sha256: str, workspace: Path | None) -> None:
        """Fail closed unless the reconstructed head and the workspace match what was checkpointed.

        ``None``: the caller checked the workspace against the ledger, which is ahead of the checkpoint."""
        if prefix_sha256 != self.prefix_sha256:
            raise CheckpointError("checkpoint_integrity_failed", "head")
        if workspace is not None and workspace_digest(workspace) != self.workspace_sha256:
            raise CheckpointError("checkpoint_integrity_failed", "workspace")
        for index, message in enumerate(self.messages):
            if not isinstance(message, dict) or message.get("role") not in ("user", "assistant", "tool"):
                raise CheckpointError("checkpoint_integrity_failed", f"message_{index}")


class CheckpointStore:
    """Latest checkpoint per process plus an append-only steering journal, in a Praxis ``SQLiteStore``."""

    def __init__(self, store: SQLiteStore):
        self.store = store
        with store._transaction() as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS harness_checkpoints "
                               "(process_id TEXT PRIMARY KEY, turn INTEGER, payload BLOB)")
            connection.execute("CREATE TABLE IF NOT EXISTS harness_steers "
                               "(seq INTEGER PRIMARY KEY AUTOINCREMENT, process_id TEXT, body TEXT)")

    def save(self, snapshot: RunSnapshot) -> None:
        with self.store._transaction() as connection:
            connection.execute("INSERT INTO harness_checkpoints VALUES(?,?,?) ON CONFLICT(process_id) DO UPDATE "
                               "SET turn=excluded.turn, payload=excluded.payload",
                               (snapshot.process_id, snapshot.turn, snapshot.to_bytes()))

    def load(self, process_id: str) -> RunSnapshot | None:
        with self.store._transaction() as connection:
            row = connection.execute("SELECT payload FROM harness_checkpoints WHERE process_id=?",
                                     (process_id,)).fetchone()
        return None if row is None else RunSnapshot.from_bytes(bytes(row[0]))

    def steer(self, process_id: str, message: str) -> int:
        if not isinstance(message, str) or not message.strip() or len(message) > MAX_STEER_CHARS:
            raise CheckpointError("invalid_steering_message")
        return self.attach(process_id, {"steering": message})

    def attach(self, process_id: str, content: dict[str, Any]) -> int:
        """Journal the exact content of a future tail ``user`` message (steering or a playbook)."""
        body = json.dumps(content, ensure_ascii=False, sort_keys=True)
        with self.store._transaction() as connection:
            cursor = connection.execute("INSERT INTO harness_steers(process_id, body) VALUES(?,?)",
                                        (process_id, body))
            return int(cursor.lastrowid or 0)

    def steers_after(self, process_id: str, seq: int) -> list[tuple[int, str]]:
        with self.store._transaction() as connection:
            return [(int(s), str(b)) for s, b in connection.execute(
                "SELECT seq, body FROM harness_steers WHERE process_id=? AND seq>? ORDER BY seq", (process_id, seq))]
