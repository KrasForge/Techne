"""Read-only MCP surface over the capture archive (CAPTURE-04).

``python -m techne.capture.mcp --archive DIR`` serves three tools over stdio:

- ``search_captures(query, limit)``: compact rows of derived artifacts whose text matches.
- ``get_span(derived_id)``: the exact excerpt with its ``locator.v1``, re-verified against the raw
  blob on every call (``verified: true``). Text is bounded to ``MAX_TEXT`` characters, with
  ``truncated`` set beyond that.
- ``extract_clip(derived_id)``: the raw bytes a locator names (a WAV span, a byte range) as base64.
  It is usually large, so Techne's meta-bridge spills it to a content-addressed workspace file.

Nothing here writes. Techne reaches these tools through ``invoke_capability`` with an executor grant
for ``mcp:techne-capture/<tool>``.
"""

import argparse
import base64
import hashlib
import io
import wave
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from techne.capture.archive import Archive
from techne.capture.locator import parse
from techne.contract import ContractError

MAX_TEXT = 1500
MAX_ROWS = 20


def build(archive: Archive) -> FastMCP:
    server = FastMCP("techne-capture")

    def find(derived_id: str) -> dict[str, Any]:
        for item in archive.derived():
            if item["derived_id"] == derived_id:
                return item
        raise ContractError("span_not_found", derived_id)

    @server.tool()
    def search_captures(query: str, limit: int = 8) -> dict[str, Any]:
        """Find extracted spans (paragraphs, table cells, transcript segments) whose text matches."""
        terms = [t for t in query.lower().split() if len(t) > 1]
        rows = []
        for item in archive.derived():
            text = str(item["payload"].get("text") or "")
            score = sum(t in text.lower() for t in terms)
            if score:
                rows.append((-score, item["derived_id"], item["kind"], text[:80]))
        rows.sort()
        return {"cols": ["derived_id", "kind", "preview"],
                "rows": [[d, k, p] for _, d, k, p in rows[: min(max(limit, 1), MAX_ROWS)]]}

    @server.tool()
    def get_span(derived_id: str) -> dict[str, Any]:
        """Return one extracted span's text (bounded) with its verified locator.v1."""
        item = find(derived_id)
        locator = parse(item["locator"])
        resolved = archive.resolve(locator)  # re-verified against the raw blob on every call
        text = item["payload"].get("text")
        if text is None and "bytes" in resolved and locator.kind == "bytes":
            text = resolved["bytes"].decode("utf-8", errors="replace")
        text = "" if text is None else str(text)
        return {"derived_id": derived_id, "kind": item["kind"], "text": text[:MAX_TEXT],
                "truncated": len(text) > MAX_TEXT, "locator": locator.to_dict(), "verified": True,
                "extractor_version": item["extractor_version"],
                "degraded_extraction": item["payload"].get("degraded_extraction")}

    @server.tool()
    def extract_clip(derived_id: str) -> dict[str, Any]:
        """Return the raw bytes a span's locator names (a WAV clip for media spans), base64-encoded."""
        item = find(derived_id)
        locator = parse(item["locator"])
        resolved = archive.resolve(locator)
        if "bytes" not in resolved:
            raise ContractError("not_clippable", locator.kind)
        raw = resolved["bytes"]
        if locator.kind == "media_span":
            buffer = io.BytesIO()
            with wave.open(buffer, "wb") as writer:
                writer.setnchannels(resolved["channels"])
                writer.setsampwidth(resolved["width"])
                writer.setframerate(resolved["rate"])
                writer.writeframes(raw)
            raw = buffer.getvalue()
        return {"derived_id": derived_id, "locator": locator.to_dict(), "verified": True,
                "mime_type": "audio/wav" if locator.kind == "media_span" else "application/octet-stream",
                "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw),
                "base64": base64.b64encode(raw).decode()}

    return server


def main() -> None:
    parser = argparse.ArgumentParser(prog="techne-capture-mcp")
    parser.add_argument("--archive", type=Path, required=True)
    args = parser.parse_args()
    build(Archive(args.archive)).run()


if __name__ == "__main__":
    main()
