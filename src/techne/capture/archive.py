"""Immutable raw-media archive and coordinate store (CAPTURE-01).

Blobs are content-addressed and write-once at ``blobs/<aa>/<sha256>``. Each is written to
``blobs/tmp/``, fsynced, then hard-linked into place, which never replaces an existing file, and
the directory is fsynced. Only then is the capture journaled. The journal is SQLite (WAL,
``synchronous=FULL``) and append-only: triggers abort every ``UPDATE`` and ``DELETE``. A capture
row records ``{capture_id, sha256, mime_type, bytes, captured_at_utc, source_uri_or_device,
redaction_policy_version}``. A derived artifact (transcript segment, extracted paragraph, table
cell, ...) must carry a ``locator.v1`` into its parent capture, or it is rejected with
``missing_source_locator``.

Crash safety: a crash before the journal commit leaves at most a temporary file or an unreferenced
blob. ``recover()`` removes both, because neither was ever committed. A journal row always points at
a fully written, fsynced blob, so recovery leaves no half-committed blob and no orphaned row.
"""

import hashlib
import json
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from techne.contract import ContractError, canonical, is_sha256, require, sha256_file
from techne.capture.locator import Locator, parse, resolve

UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z")
SCHEMA = """
CREATE TABLE IF NOT EXISTS captures (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, capture_id TEXT NOT NULL UNIQUE, sha256 TEXT NOT NULL,
    mime_type TEXT NOT NULL, bytes INTEGER NOT NULL, captured_at_utc TEXT NOT NULL,
    source_uri_or_device TEXT NOT NULL, redaction_policy_version TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'raw');
CREATE TABLE IF NOT EXISTS derived (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, derived_id TEXT NOT NULL UNIQUE,
    capture_id TEXT NOT NULL REFERENCES captures(capture_id), locator TEXT NOT NULL, kind TEXT NOT NULL,
    extractor_version TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS captures_no_update BEFORE UPDATE ON captures BEGIN SELECT RAISE(ABORT, 'append_only'); END;
CREATE TRIGGER IF NOT EXISTS captures_no_delete BEFORE DELETE ON captures BEGIN SELECT RAISE(ABORT, 'append_only'); END;
CREATE TRIGGER IF NOT EXISTS derived_no_update BEFORE UPDATE ON derived BEGIN SELECT RAISE(ABORT, 'append_only'); END;
CREATE TRIGGER IF NOT EXISTS derived_no_delete BEFORE DELETE ON derived BEGIN SELECT RAISE(ABORT, 'append_only'); END;
"""


@dataclass(frozen=True)
class Capture:
    seq: int
    capture_id: str
    sha256: str
    mime_type: str
    bytes: int
    captured_at_utc: str
    source_uri_or_device: str
    redaction_policy_version: str
    kind: str = "raw"

    def to_dict(self) -> dict[str, Any]:
        return {"seq": self.seq, "capture_id": self.capture_id, "sha256": self.sha256, "mime_type": self.mime_type,
                "bytes": self.bytes, "captured_at_utc": self.captured_at_utc,
                "source_uri_or_device": self.source_uri_or_device,
                "redaction_policy_version": self.redaction_policy_version, "kind": self.kind}


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Archive:
    def __init__(self, root: Path):
        self.root = root
        self.blobs = root / "blobs"
        self.tmp = self.blobs / "tmp"
        self.tmp.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(root / "journal.sqlite", isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def blob_path(self, sha256: str) -> Path:
        require(is_sha256(sha256), "invalid_capture", "sha256")
        return self.blobs / sha256[:2] / sha256

    def _store_blob(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        final = self.blob_path(digest)
        if final.exists():
            require(sha256_file(final) == digest, "archive_corrupt", f"blob {digest} differs from its name")
            return digest
        final.parent.mkdir(exist_ok=True)
        temporary = self.tmp / f"{digest}.{os.getpid()}.tmp"
        with temporary.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, final)  # never replaces: write-once
        except FileExistsError:
            pass
        finally:
            temporary.unlink(missing_ok=True)
        _fsync_dir(final.parent)
        return digest

    def ingest(self, data: bytes, mime_type: str, captured_at_utc: str, source_uri_or_device: str,
               redaction_policy_version: str, kind: str = "raw") -> Capture:
        """Store the blob, then journal the capture. Identical captures are idempotent."""
        require(isinstance(mime_type, str) and "/" in mime_type, "invalid_capture", "mime_type")
        require(isinstance(captured_at_utc, str) and bool(UTC.fullmatch(captured_at_utc)), "invalid_capture",
                "captured_at_utc must be ISO-8601 UTC (…Z)")
        require(isinstance(source_uri_or_device, str) and source_uri_or_device != "", "invalid_capture", "source")
        require(isinstance(redaction_policy_version, str) and redaction_policy_version != "", "invalid_capture",
                "redaction_policy_version")
        digest = self._store_blob(data)
        record: dict[str, Any] = {"sha256": digest, "mime_type": mime_type, "bytes": len(data), "captured_at_utc": captured_at_utc,
                  "source_uri_or_device": source_uri_or_device, "redaction_policy_version": redaction_policy_version,
                  "kind": kind}
        capture_id = "cap_" + hashlib.sha256(canonical(record)).hexdigest()[:32]
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT seq FROM captures WHERE capture_id=?", (capture_id,)).fetchone()
            if row is None:
                cursor = self.db.execute(
                    "INSERT INTO captures(capture_id, sha256, mime_type, bytes, captured_at_utc, source_uri_or_device,"
                    " redaction_policy_version, kind) VALUES(?,?,?,?,?,?,?,?)",
                    (capture_id, digest, mime_type, len(data), captured_at_utc, source_uri_or_device,
                     redaction_policy_version, kind))
                seq = int(cursor.lastrowid or 0)
            else:
                seq = int(row[0])
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        return Capture(seq, capture_id, **record)

    def get(self, capture_id: str) -> Capture:
        row = self.db.execute("SELECT seq, capture_id, sha256, mime_type, bytes, captured_at_utc, source_uri_or_device,"
                              " redaction_policy_version, kind FROM captures WHERE capture_id=?",
                              (capture_id,)).fetchone()
        if row is None:
            raise ContractError("capture_not_found", capture_id)
        return Capture(*row)

    def captures(self, after_seq: int = 0, limit: int = 1000) -> list[Capture]:
        rows = self.db.execute("SELECT seq, capture_id, sha256, mime_type, bytes, captured_at_utc, source_uri_or_device,"
                               " redaction_policy_version, kind FROM captures WHERE seq>? ORDER BY seq LIMIT ?",
                               (after_seq, limit)).fetchall()
        return [Capture(*row) for row in rows]

    def read(self, capture: Capture) -> bytes:
        data = self.blob_path(capture.sha256).read_bytes()
        require(hashlib.sha256(data).hexdigest() == capture.sha256, "archive_corrupt", capture.capture_id)
        return data

    def resolve(self, locator: Locator) -> dict[str, Any]:
        capture = self.get(locator.capture_id)
        require(capture.sha256 == locator.capture_sha256, "invalid_locator", "locator names other bytes")
        return resolve(locator, self.read(capture), capture.mime_type)

    def add_derived(self, capture_id: str, locator: Any, kind: str, extractor_version: str,
                    payload: dict[str, Any]) -> str:
        """Journal a derived artifact. It must carry a ``locator.v1`` into ``capture_id``."""
        if locator is None:
            raise ContractError("missing_source_locator", f"{kind} without a locator.v1")
        parsed = parse(locator)
        require(parsed.capture_id == capture_id, "missing_source_locator", "locator names another capture")
        self.resolve(parsed)  # the coordinates must exist in the parent now, not only in theory
        require(isinstance(extractor_version, str) and extractor_version != "", "invalid_derived", "extractor_version")
        body = canonical({"capture_id": capture_id, "locator": parsed.to_dict(), "kind": kind,
                          "extractor_version": extractor_version, "payload": payload})
        derived_id = "drv_" + hashlib.sha256(body).hexdigest()[:32]
        self.db.execute("INSERT OR IGNORE INTO derived(derived_id, capture_id, locator, kind, extractor_version, payload)"
                        " VALUES(?,?,?,?,?,?)", (derived_id, capture_id, json.dumps(parsed.to_dict(), sort_keys=True),
                                                 kind, extractor_version, json.dumps(payload, sort_keys=True)))
        return derived_id

    def derived(self, capture_id: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT derived_id, capture_id, locator, kind, extractor_version, payload FROM derived"
        rows = self.db.execute(query + (" WHERE capture_id=? ORDER BY seq" if capture_id else " ORDER BY seq"),
                               (capture_id,) if capture_id else ()).fetchall()
        return [{"derived_id": d, "capture_id": c, "locator": json.loads(loc), "kind": k, "extractor_version": v,
                 "payload": json.loads(p)} for d, c, loc, k, v, p in rows]

    def recover(self) -> dict[str, int]:
        """Remove what a crash left uncommitted: temporary files and blobs no capture references."""
        removed_tmp = 0
        for item in self.tmp.iterdir():
            item.unlink()
            removed_tmp += 1
        referenced = {row[0] for row in self.db.execute("SELECT sha256 FROM captures")}
        removed_orphans = 0
        for directory in self.blobs.iterdir():
            if directory == self.tmp or not directory.is_dir():
                continue
            for blob in directory.iterdir():
                if blob.name not in referenced:
                    blob.unlink()
                    removed_orphans += 1
        return {"temporary_files": removed_tmp, "unreferenced_blobs": removed_orphans}

    def verify(self) -> list[str]:
        """Offline verifier: every blob matches its digest and every derived locator resolves inside its
        parent. Returns the problems found; an empty list means the archive verifies."""
        problems = []
        for capture in self.captures(limit=1 << 62):
            path = self.blob_path(capture.sha256)
            if not path.is_file():
                problems.append(f"{capture.capture_id}: blob missing")
            elif sha256_file(path) != capture.sha256 or path.stat().st_size != capture.bytes:
                problems.append(f"{capture.capture_id}: blob digest differs")
        for item in self.derived():
            try:
                self.resolve(parse(item["locator"]))
            except ContractError as exc:
                problems.append(f"{item['derived_id']}: {exc.code} {exc.detail}")
        return problems

