"""CAPTURE-01: immutable raw-media archive and coordinate store."""

import os
import random
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from techne.capture.archive import Archive
from techne.capture.locator import wav_frames
from techne.cli import main
from techne.contract import ContractError

from capture_fixtures import simple_pdf, wav

FIXTURES = Path(__file__).parent / "fixtures"
AT = "2026-12-18T09:30:00Z"


def locator(capture, kind, **coordinates):
    return {"v": 1, "capture_id": capture.capture_id, "capture_sha256": capture.sha256, "kind": kind, **coordinates}


def test_every_locator_kind_resolves_to_exact_bytes_and_the_offline_verifier_agrees(tmp_path):
    archive = Archive(tmp_path)
    html = archive.ingest(b"<html><body><p>Quote me exactly.</p></body></html>", "text/html", AT,
                          "https://example.org/a", "privacy-v3")
    pdf = archive.ingest(simple_pdf(), "application/pdf", AT, "file:///papers/a.pdf", "privacy-v3")
    audio_bytes = wav(2.0, tones=((0.5, 1.0, 440.0),))
    audio = archive.ingest(audio_bytes, "audio/wav", AT, "device:mic-0", "privacy-v3")
    archive.add_derived(html.capture_id, locator(html, "bytes", start=15, end=32), "quote", "html-v1",
                        {"text": "Quote me exactly."})
    archive.add_derived(pdf.capture_id, locator(pdf, "pdf_bbox", page=2, bbox=[72, 685, 300, 735]), "paragraph",
                        "pdf-v1", {"text": "Page 2 heading"})
    archive.add_derived(audio.capture_id, locator(audio, "media_span", start_ms=500, end_ms=1000), "segment",
                        "asr-v1", {"speaker": "A"})
    assert archive.verify() == []
    from techne.capture.locator import parse
    assert archive.resolve(parse(locator(html, "bytes", start=15, end=32)))["bytes"] == b"Quote me exactly."
    span = archive.resolve(parse(locator(audio, "media_span", start_ms=500, end_ms=1000)))
    assert span["bytes"] == wav_frames(audio_bytes, 500, 1000)[0] and len(span["bytes"]) == 8000 * 2
    assert archive.resolve(parse(locator(pdf, "pdf_bbox", page=1, bbox=[0, 0, 612, 792])))["mediabox"] == [0, 0, 612, 792]
    again = archive.ingest(simple_pdf(), "application/pdf", AT, "file:///papers/a.pdf", "privacy-v3")
    assert again.capture_id == pdf.capture_id and len(archive.captures()) == 3        # idempotent


def test_coordinate_less_or_impossible_derived_artifacts_are_rejected(tmp_path):
    archive = Archive(tmp_path)
    pdf = archive.ingest(simple_pdf(1), "application/pdf", AT, "file:///p.pdf", "v1")
    other = archive.ingest(b"other", "text/plain", AT, "file:///o.txt", "v1")
    for bad in (None, {"text": "no coordinates"}):
        with pytest.raises(ContractError) as caught:
            archive.add_derived(pdf.capture_id, bad, "paragraph", "pdf-v1", {})
        assert caught.value.code == "missing_source_locator"
    with pytest.raises(ContractError) as caught:
        archive.add_derived(pdf.capture_id, locator(other, "bytes", start=0, end=2), "x", "v", {})
    assert caught.value.code == "missing_source_locator"
    for bad in (locator(pdf, "pdf_bbox", page=2, bbox=[0, 0, 10, 10]),
                locator(pdf, "pdf_bbox", page=1, bbox=[500, 700, 700, 800]),
                locator(pdf, "media_span", start_ms=0, end_ms=10)):
        with pytest.raises(ContractError) as caught:
            archive.add_derived(pdf.capture_id, bad, "x", "v", {})
        assert caught.value.code in ("invalid_locator", "unsupported_media_for_locator")
    with pytest.raises(ContractError) as caught:
        archive.add_derived(pdf.capture_id, {**locator(pdf, "bytes", start=0, end=4), "note": "x"}, "x", "v", {})
    assert caught.value.code == "invalid_locator"


def test_blobs_are_write_once_and_the_journal_is_append_only(tmp_path):
    archive = Archive(tmp_path)
    capture = archive.ingest(b"original bytes", "text/plain", AT, "file:///a", "v1")
    archive.add_derived(capture.capture_id, locator(capture, "bytes", start=0, end=8), "span", "v1", {})
    for statement in ("UPDATE captures SET mime_type='x'", "DELETE FROM captures", "DELETE FROM derived"):
        with pytest.raises(sqlite3.IntegrityError, match="append_only"):
            archive.db.execute(statement)
    path = archive.blob_path(capture.sha256)
    path.chmod(0o644)
    path.write_bytes(b"silently edited")
    problems = archive.verify()
    assert problems[0] == f"{capture.capture_id}: blob digest differs"
    assert problems[1].endswith(f"archive_corrupt {capture.capture_id}")      # its derived span is flagged too
    with pytest.raises(ContractError) as caught:
        archive.ingest(b"original bytes", "text/plain", AT, "file:///a", "v1")   # never trusts or rewrites it
    assert caught.value.code == "archive_corrupt"
    assert main(["capture", "verify", "--archive", str(tmp_path)]) == 1


def check_invariants(root):
    archive = Archive(root)
    report = archive.recover()
    assert archive.verify() == []
    assert not list(archive.tmp.iterdir())
    referenced = {c.sha256 for c in archive.captures(limit=1 << 30)}
    on_disk = {p.name for d in archive.blobs.iterdir() if d != archive.tmp for p in d.iterdir()}
    assert on_disk == referenced                                   # no orphan blob, no row without a blob
    captures = {c.capture_id for c in archive.captures(limit=1 << 30)}
    assert {d["capture_id"] for d in archive.derived()} <= captures
    count = len(captures)
    archive.close()
    return report, count


def test_sigkill_mid_write_leaves_no_half_committed_blob_or_orphaned_row(tmp_path):
    rng = random.Random(4)
    counts, cleaned = [], 0
    for round_ in range(8):
        child = subprocess.Popen([sys.executable, str(FIXTURES / "capture_writer.py"), str(tmp_path), str(round_)],
                                 stdout=subprocess.PIPE)
        assert child.stdout.readline().strip() == b"ready"
        time.sleep(rng.uniform(0.05, 0.4))
        os.kill(child.pid, signal.SIGKILL)
        child.wait()
        report, count = check_invariants(tmp_path)
        cleaned += sum(report.values())
        counts.append(count)
    assert counts == sorted(counts) and counts[-1] > 8
    # A crash exactly between the blob link and the journal commit leaves an unreferenced blob.
    archive = Archive(tmp_path)
    digest = archive._store_blob(b"never journaled")
    (archive.tmp / "half.tmp").write_bytes(b"partial")
    assert archive.recover() == {"temporary_files": 1, "unreferenced_blobs": 1}
    assert not archive.blob_path(digest).exists() and archive.verify() == []
