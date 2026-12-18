"""The authoring operations behind the COMPOSE-04 MCP bridge.

Techne drafts and revises a ``composition.v1`` project inside its staging Workspace without any
rendering dependency of its own:

- ``inspect_outline``: blocks with depth, role, citations and a short preview.
- ``patch_block``: edit text, caption, role or citations, optionally adding citation keys for
  claims pulled from Noesis.
- ``audit_citations``: lock newly cited claims, run the COMPOSE-02 audit and a layout check (any
  typeset line wider than the text column is ``layout_overflow``), and record the result.
- ``render_preview``: typeset a page and write it as SVG under ``.praxis/previews/``, with overflow
  boxes outlined in red, so a multimodal model can look at it.
- ``stage_publication``: build the gated release (COMPOSE-02 export plus COMPOSE-03 targets) under
  ``publication/`` and write a ``praxis.effect-proposal`` v1 (``artifact_publish``) to
  ``.praxis/effects/``. It is validated with Praxis's own parser and released only after Modulo
  Reviewer Inbox approval.

Fail-closed rules:

- ``patch_block`` won't remove a citation, or move a block out of ``cited_fact``/``quote``,
  without an ``audit_reason``. The change is then recorded as an audit delta in
  ``.compose/audit-deltas.jsonl``.
- ``stage_publication`` refuses a draft whose latest clean audit isn't for its exact current bytes
  (``unaudited_draft``).
"""

import json
import re
import tempfile
from pathlib import Path
from typing import Any

from praxis.kernel.proposals import PROPOSAL_PREFIX, ProposalError, parse_proposal

from techne.compose.build import build, build_pdf, network_off, verified_assets
from techne.compose.citations import NoesisSource, Project, _entry, audit, export_release
from techne.compose.schema import serialize, walk
from techne.contract import ContractError, atomic_write, pretty, sha256_bytes, write_once
from techne.pdf import text_width

COLUMN = 468.0
FACTUAL = ("cited_fact", "quote")
KEY = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")
OP = re.compile(r"BT /(F\d) ([\d.]+) Tf ([\d.-]+) ([\d.-]+) Td \((.*)\) Tj ET")
RECT = re.compile(r"([\d.-]+) ([\d.-]+) ([\d.-]+) ([\d.-]+) re S")


class Authoring:
    def __init__(self, project: Path, workspace: Path, noesis: NoesisSource, override_keys: dict[str, bytes] | None = None):
        self.project = Project(project)
        self.workspace = workspace.resolve()
        self.noesis = noesis
        self.keys = dict(override_keys or {})

    @property
    def deltas(self) -> Path:
        return self.project.root / ".compose" / "audit-deltas.jsonl"

    @property
    def last_audit(self) -> Path:
        return self.project.root / ".compose" / "last-audit.json"

    def _sha(self) -> str:
        return sha256_bytes(self.project.source.read_bytes())

    def inspect_outline(self) -> dict[str, Any]:
        doc = self.project.doc()
        depth: dict[str | None, int] = {None: 0}
        rows = []
        for block, parent, _ in walk(doc["blocks"]):
            depth[block["id"]] = depth[parent] + 1
            text = block.get("title") or block.get("text") or block.get("caption") or " / ".join(block.get("items", []))
            rows.append({"id": block["id"], "type": block["type"], "role": block["role"], "depth": depth[block["id"]],
                         "preview": str(text)[:90], "cites": block.get("cites", [])})
        return {"composition_sha256": self._sha(), "title": doc["title"], "blocks": rows,
                "citations": sorted(doc.get("citations", {}))}

    def patch_block(self, block_id: str, *, text: str | None = None, caption: str | None = None, role: str | None = None,
                    cites: list[str] | None = None, new_citations: dict[str, str] | None = None,
                    asset: str | None = None, new_assets: dict[str, dict[str, str]] | None = None,
                    audit_reason: str | None = None) -> dict[str, Any]:
        doc = self.project.doc()
        before_sha = self._sha()
        target = next((b for b, _, _ in walk(doc["blocks"]) if b["id"] == block_id), None)
        if target is None:
            raise ContractError("block_not_found", block_id)
        before = json.loads(json.dumps(target))
        for key, claim in (new_citations or {}).items():
            doc.setdefault("citations", {})[key] = {"noesis_claim_id": claim}
        for key, entry in (new_assets or {}).items():
            doc.setdefault("assets", {})[key] = dict(entry)
        for field, value in (("text", text), ("caption", caption), ("role", role), ("cites", cites), ("asset", asset)):
            if value is not None:
                target[field] = value
        removed = sorted(set(before.get("cites", [])) - set(target.get("cites", [])))
        downgraded = before["role"] in FACTUAL and target["role"] not in FACTUAL
        delta = None
        if removed or downgraded:
            if not isinstance(audit_reason, str) or not audit_reason.strip():
                raise ContractError("audit_delta_required", f"{block_id}: removing citations {removed} or moving "
                                    f"{before['role']} -> {target['role']} needs an audit_reason")
            delta = {"block_id": block_id, "removed_cites": removed,
                     "role": [before["role"], target["role"]] if downgraded else None, "reason": audit_reason}
        raw = serialize(doc)  # the whole draft must still validate (no dangling citation keys)
        atomic_write(self.project.source, raw)
        if delta is not None:
            delta.update({"composition_before_sha256": before_sha, "composition_after_sha256": sha256_bytes(raw)})
            self.deltas.parent.mkdir(parents=True, exist_ok=True)
            with self.deltas.open("a") as handle:
                handle.write(json.dumps(delta, sort_keys=True) + "\n")
        return {"patched": block_id, "composition_sha256": sha256_bytes(raw), "audit_delta": delta}

    def layout_findings(self) -> list[dict[str, Any]]:
        found = []
        for block, _, _ in walk(self.project.doc()["blocks"]):
            for field in ("text", "caption", "title"):
                for word in str(block.get(field, "")).split():
                    if text_width(word) > COLUMN:
                        found.append({"code": "layout_overflow", "block_id": block["id"], "citation_key": None,
                                      "locator": None, "detail": f"unbreakable {len(word)}-character token in {field}"})
                        break
        return found

    def audit_citations(self) -> dict[str, Any]:
        doc = self.project.doc()
        current = self.project.lock()
        entries = dict(current["entries"])
        newly_locked = []
        for key, citation in sorted(doc.get("citations", {}).items()):
            if key in entries:
                continue  # never silently relock: a changed source must surface as stale
            raw = self.noesis.resolve(citation["noesis_claim_id"])
            if raw is None:
                continue
            entry = _entry(raw)
            write_once(self.project.bundle_path(entry["bundle_sha256"]), raw)
            entries[key] = entry
            newly_locked.append(key)
        if newly_locked:
            atomic_write(self.project.lock_path, pretty({"schema": current["schema"], "entries": entries}))
        found = audit(self.project, self.noesis) + self.layout_findings()
        result = {"composition_sha256": self._sha(), "clean": not found, "findings": found, "newly_locked": newly_locked}
        atomic_write(self.last_audit, pretty(result))
        return result

    def render_preview(self, page: int = 1) -> dict[str, Any]:
        doc = self.project.doc()
        with network_off(), tempfile.TemporaryDirectory() as tmp:
            writer = build_pdf(doc, verified_assets(self.project, doc), self.project.lock(), Path(tmp))
        pages = writer.pages
        if not 1 <= page <= len(pages):
            raise ContractError("page_not_found", f"{page} of {len(pages)}")
        parts, overflow = [], []
        for op in pages[page - 1].ops:
            if m := OP.fullmatch(op):
                font, size, x, y, text = m.group(1), float(m.group(2)), float(m.group(3)), float(m.group(4)), m.group(5)
                text = text.replace("\\(", "(").replace("\\)", ")").replace("\\\\", "\\")
                width = text_width(text, font, size)
                weight = ' font-weight="bold"' if font == "F2" else ""
                family = "monospace" if font == "F3" else "Helvetica, Arial, sans-serif"
                escaped = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                parts.append(f'<text x="{x:.1f}" y="{792 - y:.1f}" font-size="{size:g}" font-family="{family}"{weight}>'
                             f"{escaped}</text>")
                if x + width > 72 + COLUMN:
                    overflow.append({"text": text[:60], "x_end": round(x + width, 1), "limit": 72 + COLUMN})
                    parts.append(f'<rect x="{x:.1f}" y="{792 - y - size:.1f}" width="{width:.1f}" height="{size * 1.3:.1f}" '
                                 'fill="none" stroke="red" stroke-width="1.5"/>')
            elif m := RECT.fullmatch(op):
                x, y, w, h = (float(v) for v in m.groups())
                parts.append(f'<rect x="{x:.1f}" y="{792 - y - h:.1f}" width="{w:.1f}" height="{h:.1f}" fill="none" '
                             'stroke="#888"/>')
        svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="612" height="792" viewBox="0 0 612 792">'
               '<rect width="612" height="792" fill="white"/>'
               f'<line x1="{72 + COLUMN}" y1="0" x2="{72 + COLUMN}" y2="792" stroke="#ddd" stroke-dasharray="4"/>'
               + "".join(parts) + "</svg>\n").encode()
        digest = sha256_bytes(svg)
        relative = f".praxis/previews/{digest}.svg"
        target = self.workspace / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(svg)
        return {"path": relative, "sha256": digest, "page": page, "pages": len(pages), "overflow": overflow}

    def stage_publication(self, key: str, target: str = "modulo:reviewer-inbox") -> dict[str, Any]:
        if not KEY.fullmatch(key):
            raise ContractError("invalid_effect_key", key)
        sha = self._sha()
        last = json.loads(self.last_audit.read_text()) if self.last_audit.exists() else None
        if last is None or not last["clean"] or last["composition_sha256"] != sha:
            raise ContractError("unaudited_draft", "run audit_citations on this exact draft until it is clean")
        relative = f"publication/{self.project.doc()['id']}-{sha[:12]}"
        out = self.workspace / relative
        if out.exists():
            raise ContractError("publication_exists", relative)
        export_release(self.project, self.noesis, out / "release", self.keys)
        manifest = build(self.project, out, ("pdf", "html"))
        proposal: dict[str, Any] = {"schema": "praxis.effect-proposal", "schema_version": 1, "kind": "artifact_publish", "target": target,
                    "payload": {"artifact_path": f"{relative}/html/index.html", "media_type": "text/html",
                                "metadata": {"composition_sha256": sha, "release_export": f"{relative}/release",
                                             "pdf": f"{relative}/pdf/document.pdf",
                                             "html_tree_sha256": manifest["targets"]["html"]["tree_sha256"],
                                             "pdf_tree_sha256": manifest["targets"]["pdf"]["tree_sha256"]}}}
        raw = json.dumps(proposal, sort_keys=True)
        path = f"{PROPOSAL_PREFIX}{key}.json"
        try:
            parse_proposal(path, raw)  # Praxis's own validation, now rather than after the run
        except ProposalError as exc:
            raise ContractError(f"invalid_effect_proposal:{exc.reason}") from None
        (self.workspace / path).parent.mkdir(parents=True, exist_ok=True)
        (self.workspace / path).write_text(raw)
        return {"staged": path, "artifact_path": proposal["payload"]["artifact_path"],
                "applies": "after verification and Reviewer Inbox approval"}
