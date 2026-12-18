"""COMPOSE-01: structured composition graph and the closed composition.v1 schema."""

import json
from pathlib import Path

import pytest

from techne.cli import main
from techne.compose.schema import diff, parse, serialize
from techne.contract import ContractError

from compose_fixtures import doc

SOURCE = Path(__file__).parent / "fixtures" / "compose" / "tariff-essay.composition.json"


def test_round_trip_parse_serialize_is_byte_identical(tmp_path):
    raw = SOURCE.read_bytes()
    assert serialize(parse(raw)) == raw
    assert main(["compose", "fmt", "--check", str(SOURCE)]) == 0
    minified = tmp_path / "draft.composition.json"
    minified.write_text(json.dumps(json.loads(raw), separators=(",", ":"), sort_keys=True))
    assert main(["compose", "fmt", "--check", str(minified)]) == 1
    assert main(["compose", "fmt", str(minified)]) == 0
    assert minified.read_bytes() == raw                       # one canonical form, whatever the input layout
    assert serialize(parse(serialize(parse(raw)))) == raw


def edit(path, value):
    def apply(d):
        target = d
        for key in path[:-1]:
            target = target[key]
        if value is DELETE:
            del target[path[-1]]
        else:
            target[path[-1]] = value
        return d
    return apply


DELETE = object()


@pytest.mark.parametrize("mutate, where", [
    (edit(["blocks", 0, "children", 0, "style"], "bold"), "$.blocks[0].children[0]: unknown field"),
    (edit(["layout"], {"columns": 2}), "$: unknown field"),
    (edit(["blocks", 1, "children", 2, "id"], "fact-pass"), "duplicate block id fact-pass"),
    (edit(["blocks", 0, "children", 0, "refs"], ["no-such-block"]), "dangling reference no-such-block"),
    (edit(["blocks", 0, "children", 1, "cites"], ["noesis:claim/missing"]), "dangling citation noesis:claim/missing"),
    (edit(["blocks", 1, "children", 0, "asset"], "fig-missing"), "dangling asset fig-missing"),
    (edit(["blocks", 0, "role"], "cited_fact"), "a section may only be ['structural']"),
    (edit(["blocks", 1, "children", 1, "cites"], []), "a quote names its source"),
    (edit(["blocks", 0, "children", 1, "role"], "opinion"), "may only be"),
    (edit(["schema"], "composition.v2"), "must be composition.v1"),
])
def test_unknown_fields_duplicates_and_dangling_references_fail_validation(mutate, where):
    with pytest.raises(ContractError) as caught:
        serialize(mutate(doc()))
    assert caught.value.code == "composition_schema_error" and where in caught.value.detail


def test_semantic_diff_reports_blocks_citations_and_role_changes(tmp_path):
    before = doc()
    after = doc()
    intro, evidence = after["blocks"][0]["children"], after["blocks"][1]["children"]
    intro[1]["text"] = "Across twelve ports, retail prices absorbed 45% of tariff changes."      # modified text
    intro[0]["role"] = "open_question"                                                         # role change
    after["citations"]["noesis:claim/storage"] = {"noesis_claim_id": "claim/storage-capacity"}
    intro[0]["cites"] = ["noesis:claim/storage"]                                               # cite added
    del after["citations"]["noesis:claim/perishables"]
    evidence.remove(evidence[1])                                                                # quote removed
    evidence.insert(0, {"id": "method", "type": "paragraph", "role": "structural", "text": "We pool ports."})
    intro.append(evidence.pop())                                                                # callout moved
    result = diff(before, after)
    assert result == {
        "added": ["method"], "removed": ["quote-1"],
        "modified": [{"id": "fact-pass", "fields": ["text"]}, {"id": "thesis", "fields": ["cites", "role"]}],
        "moved": [{"id": "open-1", "from": ["evidence", 2], "to": ["intro", 2]}],
        "role_changes": [{"id": "thesis", "from": "author_thesis", "to": "open_question"}],
        "block_citations": [{"id": "thesis", "added": ["noesis:claim/storage"], "removed": []}],
        "citations": {"added": ["noesis:claim/storage"], "removed": ["noesis:claim/perishables"]},
    }
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_bytes(serialize(before))
    b.write_bytes(serialize(after))
    assert main(["compose", "diff", str(a), str(b)]) == 0
