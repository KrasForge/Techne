"""Results over 2 KiB never enter the transcript (TECHNE-202, HARNESS-03).

A large result is written once to ``.praxis/artifacts/<sha256>.<json|txt>`` in the staging Workspace. The
model gets a ``techne.spill-digest-v1`` handle of at most 2 KiB: what the payload is, how it starts, and an
``artifact://<sha256>`` URI. ``read_slice`` reads any part of it by line or by byte, again at most 2 KiB at a
time, and checks the digest first, because a sandboxed command can write to the same directory.
"""

import hashlib
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from praxis_harness.skeleton import SkeletonError, language_of, skeletonize

SPILL_BYTES = 2048
SPILL_DIR = ".praxis/artifacts"  # under .praxis/: kept out of canonical publication by Praxis
URI = re.compile(r"artifact://([0-9a-f]{64})(?:#(lines|bytes)=(\d{1,12})\.\.(\d{1,12}))?")
TROUBLE = re.compile(r"\b(?:error|fatal|panic|exception|traceback|failed)\b", re.IGNORECASE)
MAX_SKELETON = 1024 * 1024


class SpillError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def size(value: Any) -> int:
    """Bytes a value takes up in the transcript."""
    return len(json.dumps(value, ensure_ascii=False).encode())


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def schema_summary(value: Any) -> Any:
    if isinstance(value, dict):
        return {_short(str(k), 48): type(v).__name__ for k, v in list(value.items())[:20]}
    if isinstance(value, list):
        first = value[0] if value else None
        return {"list": len(value), "item": schema_summary(first) if isinstance(first, dict) else type(first).__name__}
    return type(value).__name__


def text_summary(text: str, hint: str = "") -> dict[str, Any]:
    """What kind of text it is: source code, a table, or a log with the line numbers of its errors."""
    lines = text.splitlines()
    if language_of(hint) is not None:
        return {"kind": "code", "language": language_of(hint), "lines": len(lines)}
    head = [line for line in lines[:5] if line.strip()]
    for separator in ("\t", ","):
        counts = {line.count(separator) for line in head}
        prose = any(", " in line for line in head)  # commas of sentences, as in a log
        if len(head) >= 2 and len(counts) == 1 and counts != {0} and not (separator == "," and prose):
            return {"kind": "table", "rows": len(lines) - 1,
                    "columns": [_short(c.strip(), 40) for c in head[0].split(separator)[:16]]}
    trouble = [n for n, line in enumerate(lines, 1) if TROUBLE.search(line)]
    summary: dict[str, Any] = {"kind": "log", "lines": len(lines)}
    if trouble:
        summary.update({"error_lines": trouble[:12], "errors": len(trouble),
                        "first_error": _short(lines[trouble[0] - 1].strip(), 160)})
    summary["last_line"] = _short(next((line for line in reversed(lines) if line.strip()), ""), 160)
    return summary


class Writable(Protocol):
    def check(self) -> None:
        """Raise if nothing may be written any more. A ``Fence`` is one."""


def spill(workspace: Path, fence: Writable, payload: Any, *, limit: int = SPILL_BYTES, hint: str = "",
          saved: Callable[[int], None] | None = None) -> Any:
    """Return ``payload`` itself if it fits, else store it and return a handle that does.

    ``hint`` is the file name a text came from: source code is previewed as its skeleton."""
    inline = size(payload)
    if inline <= limit:
        return payload
    text = isinstance(payload, str)
    raw = (payload if text else json.dumps(payload, sort_keys=True, ensure_ascii=False, indent=1)).encode()
    digest = hashlib.sha256(raw).hexdigest()
    relative = f"{SPILL_DIR}/{digest}.{'txt' if text else 'json'}"
    fence.check()
    target = workspace / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    preview = raw[:4096].decode(errors="replace")
    summary = text_summary(payload, hint) if text else schema_summary(payload)
    language = language_of(hint)
    if text and language is not None and len(raw) <= MAX_SKELETON:
        try:
            preview = skeletonize(payload, language)
        except SkeletonError:  # only the preview is poorer: the text itself is stored
            pass
    handle = {"schema": "techne.spill-digest-v1", "uri": f"artifact://{digest}", "path": relative, "sha256": digest,
              "byte_size": len(raw), "lines": raw.count(b"\n") + (not raw.endswith(b"\n")),
              "schema_summary": summary, "head_preview": ""}
    if size(handle) > limit:
        handle["schema_summary"] = {"kind": type(payload).__name__}
    # The preview takes what is left: 400 characters of data, or as much of a skeleton as fits.
    room = limit - size(handle)
    preview = preview[:max(room, 0) if language else min(max(room, 0), 400)]
    while preview and size({**handle, "head_preview": preview}) > limit:
        preview = preview[:len(preview) * 9 // 10]
    handle["head_preview"] = preview
    if saved is not None:
        saved(max(inline - size(handle), 0))
    return handle


def _load(workspace: Path, digest: str) -> bytes:
    for suffix in ("json", "txt"):
        path = workspace / SPILL_DIR / f"{digest}.{suffix}"
        if path.is_file() and not path.is_symlink():
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != digest:
                raise SpillError("artifact_integrity_failed")
            return raw
    raise SpillError("artifact_not_found")


def read_slice(workspace: Path, uri: Any, limit: int = SPILL_BYTES) -> dict[str, Any]:
    """The part ``artifact://<id>#lines=a..b`` (1-based, inclusive) or ``#bytes=a..b`` (end exclusive) names.

    An answer never exceeds ``limit``. When it had to stop early, ``next`` is the URI of the rest."""
    match = URI.fullmatch(uri) if isinstance(uri, str) else None
    if match is None:
        raise SpillError("invalid_artifact_uri")
    digest, unit = match[1], match[2] or "lines"
    raw = _load(workspace, digest)
    first, last = (int(match[3]), int(match[4])) if match[2] else (1, 10**12)
    if last < first or (unit == "lines" and first < 1):
        raise SpillError("invalid_artifact_range")
    if unit == "lines":
        starts = [0]
        at = raw.find(b"\n")
        while at != -1 and at + 1 < len(raw):
            starts.append(at + 1)
            at = raw.find(b"\n", at + 1)
        total = len(starts)
        if first > total:
            raise SpillError("invalid_artifact_range")
        last = min(last, total)
        begin, end = starts[first - 1], starts[last] if last < total else len(raw)
    else:
        total = len(raw)
        if first >= total:
            raise SpillError("invalid_artifact_range")
        begin, end = first, min(last, total)
        while begin > 0 and raw[begin] & 0xC0 == 0x80:  # never start or stop inside a character
            begin -= 1
        while end < total and raw[end] & 0xC0 == 0x80:
            end += 1

    def answer(stop: int) -> dict[str, Any]:
        return {"uri": f"artifact://{digest}#bytes={begin}..{stop}", "content": raw[begin:stop].decode(errors="replace"),
                f"total_{unit}": total, "next": f"artifact://{digest}#bytes={stop}..{end}" if stop < end else None}

    stop = min(end, begin + limit)
    while size(answer(stop)) > limit:
        stop = begin + max((stop - begin) * 9 // 10, 1)
    if stop < end:
        if unit == "lines" and (cut := raw.rfind(b"\n", begin, stop)) != -1:
            stop = cut + 1  # whole lines, unless a single one is already too long
        while stop > begin + 1 and raw[stop] & 0xC0 == 0x80:
            stop -= 1
    result = answer(stop)
    if unit == "lines" and raw[begin:stop].endswith(b"\n") | (stop == end):
        shown = first + raw.count(b"\n", begin, stop) - raw[begin:stop].endswith(b"\n")
        result["uri"] = f"artifact://{digest}#lines={first}..{shown}"
        if stop < end:
            result["next"] = f"artifact://{digest}#lines={shown + 1}..{last}"
    return result


def prune(workspace: Path, keep: int) -> int:
    """Drop the oldest artifacts until the rest fits in ``keep`` bytes; returns how many went.

    Praxis refuses a workspace bundle over 8 MiB, so a run that spilled more would lose its result."""
    found = sorted(((p.stat().st_mtime_ns, p.stat().st_size, p) for p in (workspace / SPILL_DIR).glob("*")
                    if p.is_file() and not p.is_symlink()), reverse=True)
    total = dropped = 0
    for _, length, path in found:
        total += length
        if total > keep:
            path.unlink()
            total -= length
            dropped += 1
    return dropped
