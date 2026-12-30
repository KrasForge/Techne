"""The append-only turn ledger (TECHNE-208): every model answer and tool result, as it happens.

A turn-boundary checkpoint (``checkpoint.py``) is one state; the ledger is the way there, and the part of a
turn that came after the last boundary. A tool call is journaled before it starts (``intent``) and again with
its result. After a crash, calls with a result are not run again, calls without an intent run normally, and a
call that had started but left no result is reported to the model as interrupted instead of being repeated.

Rows are chained by SHA-256 and the table refuses updates and deletes, so an edited ledger is an error.
"""

import hashlib
import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from praxis.storage.sqlite import SQLiteStore

from praxis_harness.checkpoint import CheckpointError
from praxis_harness.limits import Spent
from praxis_harness.prefix import canonical
from praxis_harness.telemetry import TELEMETRY_DIR, cache_hit_ratio

SESSION_SCHEMA = "techne.session-v2"
INTERRUPTED = {"error": "interrupted", "detail": "The worker stopped while this call ran. Its effects are unknown: "
               "check the workspace before you repeat it."}
RACY_NS = 50_000_000  # a file this young may change again without a new timestamp


class WorkspaceHasher:
    """Digest of the workspace without telemetry, cheap to repeat: unchanged files are not read again."""

    def __init__(self, root: Path):
        self.root = root.resolve()
        self.seen: dict[str, tuple[tuple[int, int, int, int], str]] = {}

    def digest(self) -> str:
        entries = []
        now = time.time_ns()
        for directory, names, files in os.walk(self.root):
            for name in names + files:
                path = os.path.join(directory, name)
                if os.path.islink(path):
                    raise CheckpointError("checkpoint_integrity_failed", "workspace_symlink")
            for name in files:
                path = os.path.join(directory, name)
                relative = os.path.relpath(path, self.root)
                if relative.startswith(TELEMETRY_DIR + os.sep) or not os.path.isfile(path):
                    continue
                stat = os.stat(path)
                key = (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
                known = self.seen.get(relative)
                if known is None or known[0] != key:
                    with open(path, "rb") as handle:
                        known = (key, hashlib.file_digest(handle, "sha256").hexdigest())
                    if now - max(stat.st_mtime_ns, stat.st_ctime_ns) > RACY_NS:
                        self.seen[relative] = known
                entries.append([relative, known[1]])
        return hashlib.sha256(canonical(sorted(entries))).hexdigest()


@dataclass
class Tail:
    """What a resumed run picks up after the last turn boundary."""

    turn: int
    assistant: dict[str, Any] | None = None
    results: dict[str, dict[str, Any]] = field(default_factory=dict)  # call_id -> tool message
    open: set[str] = field(default_factory=set)                       # started, no result
    workspace_sha256: str | None = None  # None: as in the checkpoint
    workspace_path: str | None = None
    ended: bool = False                  # the last attempt ended in order, and the digest is of what it left


class TurnLedger:
    def __init__(self, store: SQLiteStore):
        self.store = store
        with store._transaction() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS harness_ledger (seq INTEGER PRIMARY KEY AUTOINCREMENT, "
                         "process_id TEXT, turn INTEGER, kind TEXT, body TEXT, chain TEXT)")
            conn.execute("CREATE INDEX IF NOT EXISTS harness_ledger_process ON harness_ledger(process_id, seq)")
            for operation in ("UPDATE", "DELETE"):
                conn.execute(f"CREATE TRIGGER IF NOT EXISTS harness_ledger_no_{operation.lower()} BEFORE {operation} "
                             "ON harness_ledger BEGIN SELECT RAISE(ABORT, 'ledger_is_append_only'); END")

    @staticmethod
    def _chain(previous: str, process_id: str, turn: int, kind: str, body: str) -> str:
        return hashlib.sha256(canonical([previous, process_id, turn, kind, body])).hexdigest()

    def append(self, process_id: str, turn: int, kind: str, body: dict[str, Any]) -> None:
        raw = canonical(body).decode()
        with self.store._transaction() as conn:
            row = conn.execute("SELECT chain FROM harness_ledger WHERE process_id=? ORDER BY seq DESC LIMIT 1",
                               (process_id,)).fetchone()
            conn.execute("INSERT INTO harness_ledger(process_id, turn, kind, body, chain) VALUES(?,?,?,?,?)",
                         (process_id, turn, kind, raw, self._chain(row[0] if row else "", process_id, turn, kind, raw)))

    def rows(self, process_id: str) -> list[tuple[int, str, dict[str, Any]]]:
        """Every entry in order; a broken chain fails closed."""
        try:
            with self.store._transaction() as conn:
                found = conn.execute("SELECT turn, kind, body, chain FROM harness_ledger WHERE process_id=? ORDER BY seq",
                                     (process_id,)).fetchall()
        except sqlite3.DatabaseError:
            raise CheckpointError("checkpoint_integrity_failed", "ledger") from None
        previous, entries = "", []
        for turn, kind, body, chain in found:
            if self._chain(previous, process_id, turn, kind, body) != chain:
                raise CheckpointError("checkpoint_integrity_failed", "ledger_chain")
            previous = chain
            entries.append((int(turn), str(kind), json.loads(body)))
        return entries

    def run(self, process_id: str) -> list[tuple[int, str, dict[str, Any]]]:
        """The entries of the process's present run. A dispatch that does not resume starts over: turns, results
        and spending of the runs before it stay in the ledger but no longer count."""
        rows = self.rows(process_id)
        fresh = [n for n, (_, kind, body) in enumerate(rows) if kind == "start" and not body["resumed"]]
        return rows[fresh[-1]:] if fresh else rows

    def processes(self) -> list[str]:
        with self.store._transaction() as conn:
            return [str(row[0]) for row in conn.execute(
                "SELECT process_id FROM harness_ledger GROUP BY process_id ORDER BY MIN(seq)")]

    def tail(self, process_id: str, boundary: int) -> Tail:
        """The turn after ``boundary``, as far as it got."""
        tail = Tail(boundary)
        for turn, kind, body in self.run(process_id):
            if kind == "start":
                tail.workspace_path = body["workspace_path"]
                tail.ended = False
            elif kind == "outcome" and turn in (boundary, boundary + 1):
                tail.workspace_sha256, tail.ended = body["workspace_sha256"], True
            if turn != boundary + 1:
                continue
            if kind == "model":
                tail.turn, tail.assistant, tail.results, tail.open = turn, body["message"], {}, set()
                tail.workspace_sha256 = body["workspace_sha256"]
            elif kind == "intent":
                tail.open.add(body["call_id"])
            elif kind == "result":
                tail.open.discard(body["message"]["call_id"])
                tail.results[body["message"]["call_id"]] = body["message"]
                tail.workspace_sha256 = body["workspace_sha256"]
        return tail

    def spent(self, process_id: str) -> Spent:
        spent = Spent()
        for _, kind, body in self.run(process_id):
            if kind == "model":
                spent.add(body["usage"], body["cost_usd"])
            elif kind == "reserve":  # handed to a child process, which cannot spend more
                spent.input_tokens += body.get("input_tokens", 0)
                spent.output_tokens += body.get("output_tokens", 0)
                spent.cost_usd += body.get("cost_usd", 0.0)
            elif kind == "progress":
                spent.unproductive_turns = body["unproductive_turns"]
            spent.wall_seconds += body.get("seconds", 0.0)
        return spent

    def subagents(self, process_id: str) -> int:
        return sum(kind == "reserve" and body["role"] == "lane" for _, kind, body in self.run(process_id))

    def playbook(self, process_id: str) -> str | None:
        """The digest of the playbook file that the present run started with."""
        return next((body["playbook"]["digest"] for _, kind, body in self.run(process_id)
                     if kind == "start" and body.get("playbook")), None)

    def session(self, process_id: str) -> dict[str, Any]:
        """The run as one ``techne.session-v2`` document (``schemas/techne.session-v2.json``)."""
        turns: dict[int, dict[str, Any]] = {}
        document: dict[str, Any] = {"schema": SESSION_SCHEMA, "process_id": process_id, "prefix_sha256": "", "phase": None,
                                    "status": "running", "budget": {"limits": {}, "spent": {}}, "turns": [],
                                    "artifacts": [], "attempts": 0}
        artifacts: set[str] = set()
        for turn, kind, body in self.run(process_id):
            if kind == "start":
                document.update({"prefix_sha256": body["prefix_sha256"], "status": "running",
                                 "attempts": document["attempts"] + 1, "phase": body["phase"]})
                document["budget"]["limits"] = body["limits"]
            elif kind == "phase":
                document["phase"] = body["phase"]
            elif kind == "model":
                turns[turn] = {"turn": turn, "model": body["model"], "usage": body["usage"], "cost_usd": body["cost_usd"],
                               "cache_hit_ratio": round(cache_hit_ratio(body["usage"]), 4),
                               "tool_calls": [{"call_id": c["call_id"], "name": c["name"], "status": "pending"}
                                              for c in body["message"]["tool_calls"]]}
            elif kind in ("intent", "result"):
                call_id = body["call_id"] if kind == "intent" else body["message"]["call_id"]
                for call in turns[turn]["tool_calls"]:
                    if call["call_id"] == call_id:
                        call["status"] = "started" if kind == "intent" else "done"
                        if kind == "result":
                            call["result_sha256"] = hashlib.sha256(body["message"]["content"].encode()).hexdigest()
                            artifacts.update(body["artifacts"])
            elif kind == "outcome":
                document["status"] = body["reason"]
        if not document["attempts"]:
            raise CheckpointError("process_not_found", process_id)
        document["turns"] = [turns[t] for t in sorted(turns)]
        document["artifacts"] = sorted(artifacts)
        document["budget"]["spent"] = self.spent(process_id).to_dict()
        return document
