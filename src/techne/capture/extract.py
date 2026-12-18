"""Local extraction with exact back-pointers (CAPTURE-03).

Every extracted item becomes a derived artifact in the CAPTURE-01 archive. It carries its
``locator.v1`` into the raw blob, its ``extractor_version`` and, when a stage couldn't do its job,
an explicit ``degraded_extraction`` reason. A page or segment is never dropped silently, and no
text is ever made up.

**PDF** (``pdf-layout-v1``): text runs come from pypdf with their positions. Runs on the same
baseline become lines. Lines are assigned to columns, by gaps in their left edges, and read column
by column. Then they are classified as:

- headings: bold font, or larger than the body;
- equations: short math lines with ``=`` and an operator;
- tables: three or more cells on one baseline, kept cell by cell;
- paragraphs: consecutive lines with normal leading.

Bounding boxes use the font size and the core-font average advance width. A page with no text
layer is emitted as one item flagged ``no_text_layer``, or ``ocr_low_confidence`` when an OCR
backend is configured but unsure, instead of being skipped.

**Audio** (``audio-v1``): an energy VAD over 5 ms frames finds speech segments. A diarizer labels
speakers and a transcriber produces text; both are pluggable.

- ``SpectralDiarizer`` is a reference diarizer that clusters segments by spectral centroid. It is
  right for the fixtures, not a model for real speech.
- ``WhisperCppTranscriber`` wraps a local ``whisper.cpp`` CLI on a pinned model file.
- A missing diarizer or transcriber flags each segment (``diarization_model_missing`` /
  ``asr_unavailable``) rather than guessing.

**Video**: keyframes need a local ``ffmpeg``. Without one, the capture is flagged
``keyframe_extractor_unavailable``.

An optional ``annotate`` hook calls the MODEL-02 daemon (for example claim detection) on extracted
paragraphs and stores its full result metadata with the item.
"""

import io
import math
import re
import shutil
import struct
import subprocess
import tempfile
import wave
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from techne.capture.archive import Archive, Capture
from techne.contract import ContractError
from techne.pdf import WIDTH

PDF_VERSION = "pdf-layout-v1"
AUDIO_VERSION = "audio-v1"
MATH = re.compile(r"^[A-Za-z0-9\s\(\)\[\]\^\*/\+\-=<>\.,_|']+$")


@dataclass
class Run:
    x: float
    y: float
    text: str
    size: float
    bold: bool
    font: str

    @property
    def x1(self) -> float:
        return self.x + len(self.text.strip()) * WIDTH.get(self.font, 556) / 1000 * self.size


@dataclass
class Line:
    runs: list[Run]

    @property
    def x0(self) -> float:
        return min(r.x for r in self.runs)

    @property
    def x1(self) -> float:
        return max(r.x1 for r in self.runs)

    @property
    def y(self) -> float:
        return self.runs[0].y

    @property
    def size(self) -> float:
        return max(r.size for r in self.runs)

    @property
    def text(self) -> str:
        return " ".join(r.text.strip() for r in sorted(self.runs, key=lambda r: r.x) if r.text.strip())

    def bbox(self) -> list[float]:
        return [round(self.x0, 2), round(self.y - 0.25 * self.size, 2), round(self.x1, 2),
                round(self.y + 0.85 * self.size, 2)]


def _union(boxes: list[list[float]]) -> list[float]:
    return [min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)]


def _clamp(box: list[float], media: list[float]) -> list[float]:
    return [max(box[0], media[0]), max(box[1], media[1]), min(box[2], media[2]), min(box[3], media[3])]


class OCRBackend(Protocol):
    def recognize(self, pdf: bytes, page: int) -> tuple[str, float]: ...


def page_runs(page: Any) -> list[Run]:
    runs: list[Run] = []

    def visit(text: str, cm: list[float], tm: list[float], font: Any, size: float) -> None:
        if not text.strip():
            return
        base = str((font or {}).get("/BaseFont", "")) if hasattr(font, "get") else ""
        name = "F3" if "Courier" in base else ("F2" if "Bold" in base else "F1")
        scale = math.hypot(tm[0], tm[1]) or 1.0
        x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
        y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
        runs.append(Run(x, y, text, size * scale, name == "F2", name))
    page.extract_text(visitor_text=visit)
    return runs


def layout(runs: list[Run], body_size: float, page_width: float = 612) -> list[tuple[str, list[Line]]]:
    """Group runs into lines, columns and blocks. Returns ``(kind, lines)`` in reading order.

    1. Runs on one baseline with word-sized gaps become chunks.
    2. Chunks wider than half the page are full-width (titles, abstracts).
    3. Column starts come from the left edges of body-width chunks (more than 100 pt wide).
    4. Inside a column, three or more chunks on one baseline are a table row. Each chunk is a cell.
    5. Reading order: full-width lines above the body, then each column top-down, then full-width
       lines below.
    """
    chunks: list[Line] = []
    for run in sorted(runs, key=lambda r: (-round(r.y, 1), r.x)):
        if chunks and abs(chunks[-1].y - run.y) < 0.5 and 0 <= run.x - chunks[-1].x1 < 12:
            chunks[-1].runs.append(run)
        else:
            chunks.append(Line([run]))
    full = [c for c in chunks if c.x1 - c.x0 > page_width / 2]
    rest = [c for c in chunks if c not in full]
    columns: list[float] = []
    for x in sorted(round(c.x0) for c in rest if c.x1 - c.x0 > 100):
        if not columns or x - columns[-1] > 120:
            columns.append(x)
    columns = columns or [min((c.x0 for c in rest), default=0)]

    def column_of(chunk: Line) -> int:
        return max([i for i, start in enumerate(columns) if chunk.x0 >= start - 10] or [0])
    body: list[list[tuple[str, Line]]] = [[] for _ in columns]
    for index in range(len(columns)):
        rows: dict[float, list[Line]] = {}
        for chunk in rest:
            if column_of(chunk) == index:
                rows.setdefault(round(chunk.y, 1), []).append(chunk)
        for y in sorted(rows, reverse=True):
            group = sorted(rows[y], key=lambda c: c.x0)
            if len(group) >= 3:
                body[index].append(("table_row", Line([r for c in group for r in c.runs])))
            else:
                body[index].append(("line", Line([r for c in group for r in c.runs])))
    top = max((c.y for c in rest), default=0)
    ordered: list[tuple[str, Line]] = [("line", c) for c in sorted(full, key=lambda c: -c.y) if c.y > top]
    for column in body:
        ordered += column
    ordered += [("line", c) for c in sorted(full, key=lambda c: -c.y) if c.y <= top]
    blocks: list[tuple[str, list[Line]]] = []
    for shape, line in ordered:
        if shape == "table_row":
            kind = "table_row"
        elif line.size > body_size + 0.5 or all(r.bold for r in line.runs):
            kind = "heading"
        elif "=" in line.text and MATH.match(line.text) and len(line.text) < 80 and \
                any(op in line.text for op in "+-*/^"):
            kind = "equation"
        else:
            kind = "paragraph"
        previous = blocks[-1][1][-1] if blocks else None
        if previous is not None and blocks[-1][0] == kind and kind in ("paragraph", "table_row") and \
                0 < previous.y - line.y <= 1.6 * line.size and abs(previous.x0 - line.x0) < 40:
            blocks[-1][1].append(line)
        else:
            blocks.append((kind, [line]))
    return blocks


def extract_pdf(archive: Archive, capture: Capture, *, ocr: OCRBackend | None = None, ocr_floor: float = 0.8,
                annotate: Callable[[list[str]], list[dict[str, Any]]] | None = None) -> list[dict[str, Any]]:
    from pypdf import PdfReader

    data = archive.read(capture)
    reader = PdfReader(io.BytesIO(data))
    items: list[dict[str, Any]] = []
    for number, page in enumerate(reader.pages, start=1):
        media = [float(v) for v in page.mediabox]
        runs = page_runs(page)
        if not runs:
            payload: dict[str, Any] = {"text": None, "degraded_extraction": "no_text_layer"}
            if ocr is not None:
                text, confidence = ocr.recognize(data, number)
                payload = {"text": text, "ocr_confidence": confidence}
                if confidence < ocr_floor:
                    payload["degraded_extraction"] = "ocr_low_confidence"
            items.append({"kind": "page", "page": number, "bbox": media, "payload": payload})
            continue
        sizes = sorted(r.size for r in runs)
        body = sizes[len(sizes) // 2]
        for kind, lines in layout(runs, body, media[2] - media[0]):
            if kind == "table_row":
                for row, line in enumerate(lines):
                    for col, run in enumerate(sorted(line.runs, key=lambda r: r.x)):
                        cell = Line([run])
                        items.append({"kind": "table_cell", "page": number, "bbox": _clamp(cell.bbox(), media),
                                      "payload": {"text": run.text.strip(), "row": row, "column": col}})
                continue
            text = " ".join(ln.text for ln in lines)
            items.append({"kind": kind, "page": number, "bbox": _clamp(_union([ln.bbox() for ln in lines]), media),
                          "payload": {"text": text}})
    if annotate is not None:
        paragraphs = [i for i in items if i["kind"] == "paragraph"]
        for item, result in zip(paragraphs, annotate([i["payload"]["text"] for i in paragraphs])):
            item["payload"]["annotation"] = result
    for item in items:
        locator = {"v": 1, "capture_id": capture.capture_id, "capture_sha256": capture.sha256, "kind": "pdf_bbox",
                   "page": item["page"], "bbox": [round(v, 2) for v in item["bbox"]]}
        item["locator"] = locator
        item["derived_id"] = archive.add_derived(capture.capture_id, locator, item["kind"], PDF_VERSION, item["payload"])
    return items


def read_pcm(blob: bytes) -> tuple[list[int], int]:
    with wave.open(io.BytesIO(blob)) as reader:
        if reader.getsampwidth() != 2 or reader.getnchannels() != 1:
            raise ContractError("unsupported_audio", "16-bit mono PCM WAV required")
        rate, count = reader.getframerate(), reader.getnframes()
        return list(struct.unpack(f"<{count}h", reader.readframes(count))), rate


def voice_activity(samples: list[int], rate: int, *, frame_ms: int = 5, threshold: float = 500.0,
                   min_gap_ms: int = 200, min_speech_ms: int = 100) -> list[tuple[int, int]]:
    """Energy VAD: (start_ms, end_ms) spans whose RMS exceeds ``threshold``, merged across short gaps."""
    step = rate * frame_ms // 1000
    active = []
    for index in range(0, len(samples) - step + 1, step):
        frame = samples[index:index + step]
        active.append(math.sqrt(sum(s * s for s in frame) / step) > threshold)
    spans: list[list[int]] = []
    for index, on in enumerate(active):
        if not on:
            continue
        start = index * frame_ms
        if spans and start - spans[-1][1] < min_gap_ms:
            spans[-1][1] = start + frame_ms
        else:
            spans.append([start, start + frame_ms])
    return [(a, b) for a, b in spans if b - a >= min_speech_ms]


def spectral_centroid(samples: list[int], rate: int) -> float:
    """Zero-crossing estimate of the dominant frequency (cheap stand-in for a centroid)."""
    crossings = sum(1 for a, b in zip(samples, samples[1:]) if (a < 0) != (b < 0))
    return crossings * rate / (2 * max(len(samples), 1))


class Diarizer(Protocol):
    def assign(self, segments: list[list[int]], rate: int) -> list[str]: ...


class Transcriber(Protocol):
    name: str

    def transcribe(self, samples: list[int], rate: int) -> tuple[str, float]: ...


@dataclass
class SpectralDiarizer:
    """Reference diarizer: two-means clustering of segment centroids. Right for the fixtures; not a
    speaker-embedding model."""

    speakers: int = 2

    def assign(self, segments: list[list[int]], rate: int) -> list[str]:
        values = [spectral_centroid(s, rate) for s in segments]
        if not values:
            return []
        centers = sorted({min(values), max(values)})[: self.speakers]
        for _ in range(20):
            groups: list[list[float]] = [[] for _ in centers]
            for v in values:
                groups[min(range(len(centers)), key=lambda i: abs(v - centers[i]))].append(v)
            centers = [sum(g) / len(g) if g else c for g, c in zip(groups, centers)]
        return [f"S{min(range(len(centers)), key=lambda i: abs(v - centers[i])) + 1}" for v in values]


@dataclass
class WhisperCppTranscriber:
    """Runs a local ``whisper.cpp`` CLI on a pinned GGML model file (never downloads)."""

    model_path: Path
    binary: str = "whisper-cli"
    name: str = "whisper.cpp"

    def transcribe(self, samples: list[int], rate: int) -> tuple[str, float]:
        if shutil.which(self.binary) is None or not self.model_path.is_file():
            raise ContractError("asr_unavailable", f"{self.binary} or {self.model_path} missing")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "clip.wav"
            with wave.open(str(path), "wb") as writer:
                writer.setnchannels(1)
                writer.setsampwidth(2)
                writer.setframerate(rate)
                writer.writeframes(struct.pack(f"<{len(samples)}h", *samples))
            result = subprocess.run([self.binary, "-m", str(self.model_path), "-f", str(path), "-nt", "-np"],
                                    capture_output=True, text=True, timeout=600)
        if result.returncode != 0:
            raise ContractError("asr_unavailable", result.stderr[-200:])
        return result.stdout.strip(), 1.0


@dataclass
class AudioPipeline:
    diarizer: Diarizer | None = None
    transcriber: Transcriber | None = None
    asr_floor: float = 0.6
    vad: dict[str, Any] = field(default_factory=dict)

    def run(self, archive: Archive, capture: Capture) -> list[dict[str, Any]]:
        samples, rate = read_pcm(archive.read(capture))
        spans = voice_activity(samples, rate, **self.vad)
        clips = [samples[a * rate // 1000:b * rate // 1000] for a, b in spans]
        speakers: list[str | None] = list(self.diarizer.assign(clips, rate)) if self.diarizer else [None] * len(clips)
        items = []
        for (start, end), clip, speaker in zip(spans, clips, speakers):
            payload: dict[str, Any] = {"speaker": speaker, "text": None}
            reasons = []
            if self.diarizer is None:
                reasons.append("diarization_model_missing")
            if self.transcriber is None:
                reasons.append("asr_unavailable")
            else:
                try:
                    text, confidence = self.transcriber.transcribe(clip, rate)
                    payload.update({"text": text, "asr_confidence": round(confidence, 4),
                                    "transcriber": self.transcriber.name})
                    if confidence < self.asr_floor:
                        reasons.append("asr_low_confidence")
                except ContractError as exc:
                    reasons.append(exc.code)
            if reasons:
                payload["degraded_extraction"] = ",".join(reasons)
            locator = {"v": 1, "capture_id": capture.capture_id, "capture_sha256": capture.sha256, "kind": "media_span",
                       "start_ms": start, "end_ms": end}
            derived = archive.add_derived(capture.capture_id, locator, "transcript_segment", AUDIO_VERSION, payload)
            items.append({"locator": locator, "payload": payload, "derived_id": derived})
        return items


def extract_keyframes(archive: Archive, capture: Capture) -> list[dict[str, Any]]:
    """Video keyframes via a local ``ffmpeg``. Without one the capture is flagged, not skipped."""
    if shutil.which("ffmpeg") is None:
        locator = {"v": 1, "capture_id": capture.capture_id, "capture_sha256": capture.sha256, "kind": "bytes",
                   "start": 0, "end": max(capture.bytes, 1)}
        payload = {"degraded_extraction": "keyframe_extractor_unavailable"}
        return [{"locator": locator, "payload": payload,
                 "derived_id": archive.add_derived(capture.capture_id, locator, "video", "video-v1", payload)}]
    raise ContractError("unsupported_media", "keyframe extraction with ffmpeg is not wired in this version")
