"""Deterministic multi-target build pipeline (COMPOSE-03).

One verified ``composition.v1`` project compiles to four targets:

- ``pdf``: typeset with ``techne.pdf`` (PDF core fonts, not embedded, so there's no font file to
  drift).
- ``html``: a static page with inline figures and an embedded citation inspector
  (``citations.json`` plus a script-free ``<details>`` panel per citation).
- ``deck``: HTML slides, one per top-level section.
- ``av``: a narration script and a timeline manifest with millisecond cues for audio and video
  production.

Every build follows the same rules:

- **Offline:** it runs network-off, and any socket connection raises.
- **Pinned assets:** every asset must exist with its pinned SHA-256 (``missing_asset_digest``). A
  figure may not reference anything external (``unverified_figure``).
- **No clock:** nothing reads the clock, and no output carries a timestamp.
- **Reproducible:** each target is built twice in separate staging directories and their tree
  digests must match (``non_reproducible_artifact``).
- **Atomic:** a target lands in the canonical build directory only after all of the above, by an
  atomic rename, so a failure leaves the canonical directory exactly as it was.
- **Cached:** results are cached by content (composition, asset digests, target, builder version)
  under ``.compose/cache``.
"""

import contextlib
import html
import os
import re
import shutil
import socket
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from techne.compose.citations import Project
from techne.compose.schema import serialize, walk
from techne.contract import ContractError, canonical, pretty, sha256_bytes
from techne.pdf import PDFWriter, text_width

BUILDER_VERSION = "compose-build-v1"
TARGETS = ("pdf", "html", "deck", "av")
EXTERNAL = re.compile(rb"""(?:href|src)\s*=\s*["'](?:https?:|//|file:)|@import|url\(\s*["']?(?:https?:|//)""", re.I)
WORDS_PER_SECOND = 2.5


@contextlib.contextmanager
def network_off() -> Iterator[None]:
    original = socket.socket.connect, socket.create_connection

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise ContractError("network_disabled", "builds run with the network off")
    socket.socket.connect, socket.create_connection = refuse, refuse  # type: ignore[method-assign]
    try:
        yield
    finally:
        socket.socket.connect, socket.create_connection = original  # type: ignore[method-assign]


def tree_digest(root: Path) -> tuple[str, dict[str, str]]:
    files = {p.relative_to(root).as_posix(): sha256_bytes(p.read_bytes()) for p in sorted(root.rglob("*")) if p.is_file()}
    return sha256_bytes(canonical(sorted(files.items()))), files


def verified_assets(project: Project, doc: dict[str, Any]) -> dict[str, bytes]:
    assets = {}
    for asset_id, asset in sorted(doc.get("assets", {}).items()):
        path = project.root / asset["path"]
        if not path.is_file() or path.is_symlink():
            raise ContractError("missing_asset_digest", f"{asset_id}: {asset['path']} is missing")
        data = path.read_bytes()
        if sha256_bytes(data) != asset["sha256"]:
            raise ContractError("missing_asset_digest", f"{asset_id}: digest {sha256_bytes(data)} != pinned {asset['sha256']}")
        if asset["media_type"] == "image/svg+xml" and (EXTERNAL.search(data) or b"<script" in data.lower()):
            raise ContractError("unverified_figure", f"{asset_id}: figures may not reference external resources")
        assets[asset_id] = data
    return assets


def citation_numbers(doc: dict[str, Any]) -> dict[str, int]:
    numbers: dict[str, int] = {}
    for block, _, _ in walk(doc["blocks"]):
        for key in block.get("cites", []):
            numbers.setdefault(key, len(numbers) + 1)
    return numbers


def _wrap(text: str, width: float, font: str = "F1", size: float = 10) -> list[str]:
    lines, current = [], ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if current and text_width(candidate, font, size) > width:
            lines.append(current)
            current = word
        else:
            current = candidate
    return lines + ([current] if current else [])


def build_pdf(doc: dict[str, Any], assets: dict[str, bytes], lock: dict[str, Any], out: Path) -> PDFWriter:
    writer, numbers = PDFWriter(), citation_numbers(doc)
    page = writer.page()
    y = 720.0
    figures = 0

    def ensure(space: float) -> None:
        nonlocal page, y
        if y - space < 72:
            page = writer.page()
            y = 720.0

    def lines(text: str, font: str = "F1", size: float = 10, indent: float = 0) -> None:
        nonlocal y
        for line in _wrap(text, 468 - indent, font, size):
            ensure(size + 4)
            page.text(72 + indent, y, line, font, size)
            y -= size + 4
    lines(doc["title"], "F2", 18)
    y -= 8
    for block, parent, _ in walk(doc["blocks"]):
        marks = "".join(f" [{numbers[k]}]" for k in block.get("cites", []))
        if block["type"] == "section":
            y -= 6
            lines(block["title"], "F2", 13 if parent is None else 11)
        elif block["type"] == "figure":
            figures += 1
            ensure(150)
            page.rect(72, y - 110, 468, 110)
            page.text(80, y - 20, f"[figure {block['asset']} sha256:{doc['assets'][block['asset']]['sha256'][:16]}]", "F3", 8)
            y -= 124
            lines(f"Figure {figures}: {block['caption']}{marks}", "F1", 9)
        elif block["type"] == "quote":
            lines(f"\"{block['text']}\"{marks}", "F1", 10, indent=24)
        elif block["type"] == "list":
            for item in block["items"]:
                lines(f"- {item}", "F1", 10, indent=12)
        else:
            lines(block["text"] + marks, "F1", 10)
        y -= 6
    if numbers:
        y -= 10
        lines("References", "F2", 12)
        for key, number in numbers.items():
            entry = lock.get("entries", {}).get(key, {})
            revision = f" rev {entry['source_revision_id']}" if entry else ""
            lines(f"[{number}] {doc['citations'][key]['noesis_claim_id']}{revision}", "F1", 9)
    (out / "document.pdf").write_bytes(writer.to_bytes())
    return writer


def _html_blocks(doc: dict[str, Any], assets: dict[str, bytes], numbers: dict[str, int],
                 blocks: list[dict[str, Any]], depth: int = 2) -> list[str]:
    parts = []
    for block in blocks:
        marks = "".join(f'<sup><a href="#cite-{numbers[k]}" data-citation="{html.escape(k)}">[{numbers[k]}]</a></sup>'
                        for k in block.get("cites", []))
        attrs = f'id="{block["id"]}" data-role="{block["role"]}"'
        if block["type"] == "section":
            parts.append(f"<section {attrs}><h{depth}>{html.escape(block['title'])}</h{depth}>")
            parts += _html_blocks(doc, assets, numbers, block["children"], min(depth + 1, 6))
            parts.append("</section>")
        elif block["type"] == "figure":
            svg = assets[block["asset"]].decode()
            parts.append(f'<figure {attrs} data-sha256="{doc["assets"][block["asset"]]["sha256"]}">{svg}'
                         f"<figcaption>{html.escape(block['caption'])}{marks}</figcaption></figure>")
        elif block["type"] == "quote":
            parts.append(f"<blockquote {attrs}>{html.escape(block['text'])}{marks}</blockquote>")
        elif block["type"] == "list":
            items = "".join(f"<li>{html.escape(i)}</li>" for i in block["items"])
            parts.append(f"<ul {attrs}>{items}</ul>{marks}")
        elif block["type"] == "callout":
            parts.append(f'<aside {attrs} class="callout">{html.escape(block["text"])}{marks}</aside>')
        else:
            parts.append(f"<p {attrs}>{html.escape(block['text'])}{marks}</p>")
    return parts


STYLE = ("body{font-family:system-ui,sans-serif;max-width:46rem;margin:2rem auto;line-height:1.5}"
         "[data-role=author_thesis]{border-left:3px solid #4a6fa5;padding-left:.75rem}"
         "[data-role=open_question]{font-style:italic}.callout{background:#f3f5f8;padding:.5rem}"
         "details{margin:.25rem 0}code{font-size:.85em}")


def _inspector(doc: dict[str, Any], numbers: dict[str, int], lock: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    data: dict[str, Any] = {}
    items = []
    for key, number in numbers.items():
        entry = lock.get("entries", {}).get(key)
        data[key] = {"number": number, "claim_id": doc["citations"][key]["noesis_claim_id"], "lock": entry}
        detail = (f"<code>{html.escape(entry['claim_status'])}</code> revision <code>"
                  f"{html.escape(entry['source_revision_id'])}</code> bundle <code>{entry['bundle_sha256'][:16]}</code>"
                  if entry else "<code>unlocked</code>")
        items.append(f'<li id="cite-{number}"><details><summary>[{number}] '
                     f"{html.escape(doc['citations'][key]['noesis_claim_id'])}</summary>{detail}</details></li>")
    return f'<aside id="citations"><h2>Citations</h2><ol>{"".join(items)}</ol></aside>', data


def build_html(doc: dict[str, Any], assets: dict[str, bytes], lock: dict[str, Any], out: Path) -> None:
    numbers = citation_numbers(doc)
    inspector, data = _inspector(doc, numbers, lock)
    body = "".join(_html_blocks(doc, assets, numbers, doc["blocks"]))
    page = (f'<!DOCTYPE html>\n<html lang="{doc.get("metadata", {}).get("lang", "en")}"><head><meta charset="utf-8">'
            f"<title>{html.escape(doc['title'])}</title><style>{STYLE}</style></head><body>"
            f"<article data-composition=\"{doc['id']}\"><h1>{html.escape(doc['title'])}</h1>{body}</article>"
            f"{inspector}</body></html>\n")
    (out / "index.html").write_text(page)
    (out / "citations.json").write_bytes(pretty(data))


def build_deck(doc: dict[str, Any], assets: dict[str, bytes], lock: dict[str, Any], out: Path) -> None:
    numbers = citation_numbers(doc)
    slides = [f'<section class="slide" id="slide-title"><h1>{html.escape(doc["title"])}</h1></section>']
    for block in doc["blocks"]:
        inner = "".join(_html_blocks(doc, assets, numbers, block.get("children", [block]) if block["type"] == "section"
                                     else [block], 3))
        title = html.escape(block.get("title", ""))
        slides.append(f'<section class="slide" id="slide-{block["id"]}"><h2>{title}</h2>{inner}</section>')
    style = STYLE + ".slide{min-height:90vh;border-bottom:1px solid #ccc;padding:2rem 0}"
    (out / "slides.html").write_text(f'<!DOCTYPE html>\n<html><head><meta charset="utf-8"><title>{html.escape(doc["title"])}'
                                     f"</title><style>{style}</style></head><body>{''.join(slides)}</body></html>\n")


def build_av(doc: dict[str, Any], assets: dict[str, bytes], lock: dict[str, Any], out: Path) -> None:
    script, cues, clock = [], [], 0
    for block, parent, _ in walk(doc["blocks"]):
        text = block.get("title") if block["type"] == "section" else block.get("text") or block.get("caption") or \
            " ".join(block.get("items", []))
        duration = max(1000, round(len(str(text).split()) / WORDS_PER_SECOND * 1000))
        script.append({"block_id": block["id"], "role": block["role"], "narration": text, "cites": block.get("cites", [])})
        cue: dict[str, Any] = {"block_id": block["id"], "start_ms": clock, "end_ms": clock + duration,
                               "track": "title" if block["type"] == "section" else "narration"}
        if block["type"] == "figure":
            cue.update({"track": "visual", "asset": block["asset"], "asset_sha256": doc["assets"][block["asset"]]["sha256"]})
        cues.append(cue)
        clock += duration
    (out / "script.json").write_bytes(pretty({"schema": "av-script.v1", "composition": doc["id"], "segments": script}))
    (out / "timeline.json").write_bytes(pretty({"schema": "av-timeline.v1", "duration_ms": clock, "cues": cues}))


BUILDERS: dict[str, Callable[[dict[str, Any], dict[str, bytes], dict[str, Any], Path], Any]] = {
    "pdf": build_pdf, "html": build_html, "deck": build_deck, "av": build_av}


def _replace_dir(staged: Path, final: Path) -> None:
    """Atomically put ``staged`` at ``final``; an existing ``final`` is moved aside first."""
    if final.exists():
        aside = final.with_name(f".{final.name}.old")
        shutil.rmtree(aside, ignore_errors=True)
        os.replace(final, aside)
        os.replace(staged, final)
        shutil.rmtree(aside)
    else:
        os.replace(staged, final)


def build(project: Project, out: Path, targets: tuple[str, ...] = TARGETS, *, use_cache: bool = True) -> dict[str, Any]:
    unknown = set(targets) - set(TARGETS)
    if unknown:
        raise ContractError("unknown_build_target", f"{sorted(unknown)}")
    doc = project.doc()
    lock = project.lock()
    with network_off():
        assets = verified_assets(project, doc)  # before anything is written
        inputs = sha256_bytes(canonical({"composition": serialize(doc).decode(), "lock": lock, "builder": BUILDER_VERSION,
                                         "assets": {k: sha256_bytes(v) for k, v in assets.items()}}))
        out.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=out))
        manifest: dict[str, Any] = {"schema": "build-manifest.v1", "builder": BUILDER_VERSION,
                                    "composition_sha256": sha256_bytes(serialize(doc)), "inputs_sha256": inputs,
                                    "fonts": {"pdf": "PDF core-14 (Helvetica, Helvetica-Bold, Courier; not embedded)",
                                              "html": "system-ui stack (no web fonts fetched)"},
                                    "assets": {k: sha256_bytes(v) for k, v in assets.items()}, "targets": {}}
        try:
            for target in targets:
                cache = project.root / ".compose" / "cache" / target / inputs
                first = staging / target
                if use_cache and (cache / ".tree").is_file():
                    shutil.copytree(cache, first, ignore=shutil.ignore_patterns(".tree"))
                    digest, files = tree_digest(first)
                    if digest != (cache / ".tree").read_text():
                        raise ContractError("non_reproducible_artifact", f"{target}: cache entry was modified")
                    cached = True
                else:
                    first.mkdir()
                    BUILDERS[target](doc, assets, lock, first)
                    second = staging / f".{target}-check"
                    second.mkdir()
                    BUILDERS[target](doc, assets, lock, second)
                    digest, files = tree_digest(first)
                    if tree_digest(second)[0] != digest:
                        raise ContractError("non_reproducible_artifact", f"{target}: two builds differ")
                    shutil.rmtree(second)
                    if use_cache:
                        shutil.rmtree(cache, ignore_errors=True)
                        shutil.copytree(first, cache)
                        (cache / ".tree").write_text(digest)
                    cached = False
                manifest["targets"][target] = {"tree_sha256": digest, "files": files, "cached": cached}
            for target in targets:  # every target verified: now move them into place
                _replace_dir(staging / target, out / target)
            (out / "build-manifest.json").write_bytes(pretty(manifest))
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    return manifest

