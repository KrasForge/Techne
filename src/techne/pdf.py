"""A minimal deterministic PDF writer: core fonts, text runs, rectangles and lines.

The same calls always give the same bytes: there are no timestamps, document IDs or
producer strings, objects are numbered in a fixed order, and the cross-reference offsets
follow from the content. Fonts are the PDF core fonts (Helvetica, Helvetica-Bold and Courier, in
WinAnsi encoding), so nothing is embedded and no font file can drift. Characters outside Latin-1
are written as ``?``. Used for CAPTURE-03 fixtures and COMPOSE-03's typeset target.
"""

from dataclasses import dataclass, field

FONTS = {"F1": "Helvetica", "F2": "Helvetica-Bold", "F3": "Courier"}
# Average advance widths (per 1000 units) for line-breaking estimates.
WIDTH = {"F1": 556, "F2": 611, "F3": 600}


def _escape(text: str) -> str:
    safe = text.encode("latin-1", errors="replace").decode("latin-1")
    return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)").replace("\r", " ").replace("\n", " ")


def text_width(text: str, font: str = "F1", size: float = 10) -> float:
    return len(text) * WIDTH[font] / 1000 * size


@dataclass
class Page:
    width: float
    height: float
    ops: list[str] = field(default_factory=list)

    def text(self, x: float, y: float, text: str, font: str = "F1", size: float = 10) -> None:
        self.ops.append(f"BT /{font} {size:g} Tf {x:.2f} {y:.2f} Td ({_escape(text)}) Tj ET")

    def rect(self, x: float, y: float, w: float, h: float, *, fill: bool = False) -> None:
        self.ops.append(f"{x:.2f} {y:.2f} {w:.2f} {h:.2f} re {'f' if fill else 'S'}")

    def line(self, x0: float, y0: float, x1: float, y1: float) -> None:
        self.ops.append(f"{x0:.2f} {y0:.2f} m {x1:.2f} {y1:.2f} l S")


class PDFWriter:
    def __init__(self, width: float = 612, height: float = 792):
        self.width = width
        self.height = height
        self.pages: list[Page] = []

    def page(self) -> Page:
        page = Page(self.width, self.height)
        self.pages.append(page)
        return page

    def to_bytes(self) -> bytes:
        objects: list[bytes] = []
        font_ids = {}
        for name, base in FONTS.items():
            objects.append(f"<< /Type /Font /Subtype /Type1 /BaseFont /{base} /Encoding /WinAnsiEncoding >>".encode())
            font_ids[name] = len(objects)
        fonts = " ".join(f"/{name} {oid} 0 R" for name, oid in font_ids.items())
        pages_id = len(objects) + 1 + 2 * len(self.pages)
        kids = []
        for page in self.pages:
            stream = "\n".join(page.ops).encode("latin-1")
            objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
            content_id = len(objects)
            objects.append((f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {page.width:g} {page.height:g}] "
                            f"/Resources << /Font << {fonts} >> >> /Contents {content_id} 0 R >>").encode())
            kids.append(f"{len(objects)} 0 R")
        objects.append(f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode())
        objects.append(f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode())
        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = []
        for number, body in enumerate(objects, start=1):
            offsets.append(len(out))
            out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
        xref = len(out)
        out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
        out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
        out += b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, len(objects), xref)
        return bytes(out)
