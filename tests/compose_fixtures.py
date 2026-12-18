"""A fixture composition.v1 project (COMPOSE-01..04)."""

import copy
import hashlib

FIGURE_SVG = ('<svg xmlns="http://www.w3.org/2000/svg" width="320" height="120" viewBox="0 0 320 120">'
              '<rect x="10" y="40" width="80" height="70" fill="#4a6fa5"/>'
              '<rect x="120" y="20" width="80" height="90" fill="#4a6fa5"/></svg>\n').encode()

DOC = {
    "schema": "composition.v1",
    "id": "tariff-essay",
    "title": "Who Pays for Port Tariffs?",
    "metadata": {"authors": ["A. Writer"], "lang": "en"},
    "citations": {
        "noesis:claim/pass-through-042": {"noesis_claim_id": "claim/pass-through-042"},
        "noesis:claim/perishables": {"noesis_claim_id": "claim/perishables", "note": "port panel, 2014-2024"},
    },
    "assets": {"fig-pass-through": {"path": "figures/pass-through.svg", "media_type": "image/svg+xml",
                                    "sha256": hashlib.sha256(FIGURE_SVG).hexdigest()}},
    "blocks": [
        {"id": "intro", "type": "section", "role": "structural", "title": "Introduction", "children": [
            {"id": "thesis", "type": "paragraph", "role": "author_thesis",
             "text": "Consumers, not shippers, carry most of the cost of port tariffs.", "refs": ["fact-pass"]},
            {"id": "fact-pass", "type": "paragraph", "role": "cited_fact",
             "text": "Across twelve ports, retail prices absorbed 42% of tariff changes.",
             "cites": ["noesis:claim/pass-through-042"]},
        ]},
        {"id": "evidence", "type": "section", "role": "structural", "title": "Evidence", "children": [
            {"id": "fig-1", "type": "figure", "role": "derived_figure", "asset": "fig-pass-through",
             "caption": "Pass-through by goods category."},
            {"id": "quote-1", "type": "quote", "role": "quote",
             "text": "Perishables moved first and furthest.", "cites": ["noesis:claim/perishables"]},
            {"id": "open-1", "type": "callout", "role": "open_question",
             "text": "Does pass-through fall once storage capacity expands?"},
        ]},
    ],
}


def doc():
    return copy.deepcopy(DOC)


def evidence(claim_id, status="supported", revision="rev-1", page=4):
    return {"schema": "noesis-evidence.v1", "claim_id": claim_id, "status": status,
            "source": {"uri": f"https://data.example/{claim_id}", "revision_id": revision, "as_of": "2026-12-01T00:00:00Z"},
            "locator": {"v": 1, "capture_id": "cap_" + "0" * 32, "capture_sha256": "a" * 64, "kind": "pdf_bbox",
                        "page": page, "bbox": [72, 600, 300, 640]},
            "excerpt": f"evidence for {claim_id}", "watermark": 7}


def write_evidence(root, claim_id, **kwargs):
    import json
    root.mkdir(parents=True, exist_ok=True)
    (root / (claim_id.replace("/", "__") + ".json")).write_text(json.dumps(evidence(claim_id, **kwargs), sort_keys=True))


def project(root, document=None):
    from techne.compose.schema import serialize
    root.mkdir(parents=True, exist_ok=True)
    (root / "tariff-essay.composition.json").write_bytes(serialize(document or doc()))
    (root / "figures").mkdir(exist_ok=True)
    (root / "figures" / "pass-through.svg").write_bytes(FIGURE_SVG)
    return root
