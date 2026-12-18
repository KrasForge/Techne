"""Child for the CAPTURE-01 crash test: ingest captures and derived rows until SIGKILLed."""

import os
import random
import sys
from pathlib import Path

from techne.capture.archive import Archive

archive = Archive(Path(sys.argv[1]))
rng = random.Random(int(sys.argv[2]))
print("ready", flush=True)
n = 0
while True:
    size = rng.choice([10, 4096, 512 * 1024, 3 * 1024 * 1024])
    data = os.urandom(size)
    capture = archive.ingest(data, "application/octet-stream", f"2026-12-18T10:00:{n % 60:02d}Z", "device:test", "p1")
    archive.add_derived(capture.capture_id, {"v": 1, "capture_id": capture.capture_id, "capture_sha256": capture.sha256,
                                             "kind": "bytes", "start": 0, "end": min(size, 8)}, "probe", "t1",
                        {"n": n})
    n += 1
