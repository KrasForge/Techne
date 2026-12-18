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
