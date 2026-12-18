"""``locator.v1``: closed provenance coordinates into an immutable raw capture.

Every locator names its parent by ``capture_id`` and ``capture_sha256`` and is one of:

- ``bytes``: ``{"start", "end"}``, a half-open byte range of the blob.
- ``pdf_bbox``: ``{"page", "bbox": [x0, y0, x1, y1]}``. The page is 1-based and the box is in PDF
  user units with the origin at the bottom left, inside the page's MediaBox.
- ``media_span``: ``{"start_ms", "end_ms"}``, a half-open millisecond span of the media timeline.

``resolve`` returns the exact bytes a locator names: the byte range, the PCM frames of a WAV span,
or the page and box of a PDF after checking both exist. It fails with ``invalid_locator`` when they
don't.
"""

import io
import wave
from dataclasses import dataclass
from typing import Any

from techne.contract import ContractError, closed, is_sha256, require

KINDS = {"bytes": {"start", "end"}, "pdf_bbox": {"page", "bbox"}, "media_span": {"start_ms", "end_ms"}}
CODE = "invalid_locator"


@dataclass(frozen=True)
class Locator:
    capture_id: str
    capture_sha256: str
    kind: str
    coordinates: tuple[tuple[str, Any], ...]

    def get(self, key: str) -> Any:
        return dict(self.coordinates)[key]

    def to_dict(self) -> dict[str, Any]:
        coordinates = {k: list(v) if isinstance(v, tuple) else v for k, v in self.coordinates}
        return {"v": 1, "capture_id": self.capture_id, "capture_sha256": self.capture_sha256, "kind": self.kind,
                **coordinates}


def _int(value: Any) -> bool:
    return type(value) is int and value >= 0


def parse(value: Any) -> Locator:
    require(isinstance(value, dict) and value.get("kind") in KINDS, "missing_source_locator", "locator.v1 required")
    kind = value["kind"]
    closed(value, CODE, "locator", {"v", "capture_id", "capture_sha256", "kind", *KINDS[kind]})
    require(value["v"] == 1 and isinstance(value["capture_id"], str) and value["capture_id"].startswith("cap_")
            and is_sha256(value["capture_sha256"]), CODE, "identity")
    if kind == "bytes":
        require(_int(value["start"]) and _int(value["end"]) and value["start"] < value["end"], CODE, "byte range")
    elif kind == "media_span":
        require(_int(value["start_ms"]) and _int(value["end_ms"]) and value["start_ms"] < value["end_ms"], CODE, "span")
    else:
        bbox = value["bbox"]
        require(type(value["page"]) is int and value["page"] >= 1, CODE, "page")
        require(isinstance(bbox, list) and len(bbox) == 4 and all(isinstance(v, (int, float)) for v in bbox)
                and bbox[0] < bbox[2] and bbox[1] < bbox[3], CODE, "bbox")
    coordinates = tuple(sorted((k, tuple(v) if isinstance(v, list) else v) for k, v in value.items() if k in KINDS[kind]))
    return Locator(value["capture_id"], value["capture_sha256"], kind, coordinates)


def wav_frames(blob: bytes, start_ms: int, end_ms: int) -> tuple[bytes, dict[str, int]]:
    with wave.open(io.BytesIO(blob)) as reader:
        rate, width, channels, total = (reader.getframerate(), reader.getsampwidth(), reader.getnchannels(),
                                        reader.getnframes())
        first, last = start_ms * rate // 1000, end_ms * rate // 1000
        require(last <= total, CODE, f"span ends at frame {last} beyond {total}")
        reader.setpos(first)
        frames = reader.readframes(last - first)
    return frames, {"rate": rate, "width": width, "channels": channels, "first_frame": first, "last_frame": last}


def resolve(locator: Locator, blob: bytes, mime_type: str) -> dict[str, Any]:
    """The exact content a locator names inside its parent blob (which the caller has verified)."""
    if locator.kind == "bytes":
        require(locator.get("end") <= len(blob), CODE, f"range ends at {locator.get('end')} beyond {len(blob)} bytes")
        return {"bytes": blob[locator.get("start"):locator.get("end")]}
    if locator.kind == "media_span":
        require(mime_type in ("audio/wav", "audio/x-wav", "audio/wave"), "unsupported_media_for_locator", mime_type)
        frames, info = wav_frames(blob, locator.get("start_ms"), locator.get("end_ms"))
        return {"bytes": frames, **info}
    require(mime_type == "application/pdf", "unsupported_media_for_locator", mime_type)
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(blob))
        pages = len(reader.pages)
    except (PdfReadError, ValueError) as exc:
        raise ContractError(CODE, f"unreadable pdf: {exc}") from None
    page = locator.get("page")
    require(page <= pages, CODE, f"page {page} beyond {pages}")
    box = [float(v) for v in reader.pages[page - 1].mediabox]
    x0, y0, x1, y1 = locator.get("bbox")
    require(box[0] <= x0 and box[1] <= y0 and x1 <= box[2] and y1 <= box[3], CODE, f"bbox outside page {page}")
    return {"page": page, "bbox": [x0, y0, x1, y1], "mediabox": box}
