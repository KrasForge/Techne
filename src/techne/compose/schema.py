"""``composition.v1``: the closed authoring model (COMPOSE-01).

A composition keeps intellectual structure (sections, arguments, claims, theses, figures,
citations, callouts) apart from output formatting. The source is JSON in one canonical layout:
fixed key order (identity first, then content), two-space indent, a trailing newline. So
``serialize(parse(source)) == source`` for every canonical file, and ``techne compose fmt`` brings
any valid file to that form.

Every block has a stable ``id`` and an explicit epistemic ``role``: ``cited_fact``,
``derived_figure``, ``author_thesis``, ``open_question``, ``quote`` or ``structural``. A revision
therefore diffs semantically, by block, citation and role, rather than by line.

Validation fails with ``composition_schema_error`` and a JSON path on any of: an unknown field, a
missing field, a wrong type, a role that doesn't fit the block type, a duplicate block id, or a
dangling reference (a ``refs`` block id, a ``cites`` key or a figure ``asset`` that doesn't exist).
"""

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from techne.contract import ContractError, is_sha256

SCHEMA = "composition.v1"
CODE = "composition_schema_error"
ROLES = ("cited_fact", "derived_figure", "author_thesis", "open_question", "quote", "structural")
ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
KEY = re.compile(r"[a-z0-9][a-z0-9:/_.-]{0,95}")
TOP_ORDER = ("schema", "id", "title", "metadata", "citations", "assets", "blocks")
BLOCK_ORDER = ("id", "type", "role", "title", "text", "items", "asset", "caption", "cites", "refs", "children")
TYPES: dict[str, tuple[set[str], set[str], tuple[str, ...]]] = {
    # block type -> (required fields, optional fields, allowed roles)
    "section": ({"title", "children"}, {"refs"}, ("structural",)),
    "paragraph": ({"text"}, {"cites", "refs"}, ("cited_fact", "author_thesis", "open_question", "structural")),
    "callout": ({"text"}, {"cites", "refs"}, ("cited_fact", "author_thesis", "open_question", "structural")),
    "quote": ({"text", "cites"}, {"refs"}, ("quote",)),
    "list": ({"items"}, {"cites", "refs"}, ("cited_fact", "author_thesis", "open_question", "structural")),
    "figure": ({"asset", "caption"}, {"cites", "refs"}, ("derived_figure", "structural")),
}


def _fail(path: str, message: str) -> ContractError:
    return ContractError(CODE, f"{path}: {message}")


def _keys(value: Any, path: str, required: set[str], optional: set[str]) -> None:
    if not isinstance(value, dict):
        raise _fail(path, "object required")
    if missing := required - set(value):
        raise _fail(path, f"missing {sorted(missing)}")
    if unknown := set(value) - required - optional:
        raise _fail(path, f"unknown field(s) {sorted(unknown)}")


def _text(value: Any, path: str, limit: int = 20000) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise _fail(path, "non-empty string required")


def walk(blocks: list[dict[str, Any]], parent: str | None = None) -> Iterator[tuple[dict[str, Any], str | None, int]]:
    """Every block depth-first, with its parent id and position."""
    for index, block in enumerate(blocks):
        yield block, parent, index
        yield from walk(block.get("children", []), block["id"])


def validate(doc: Any) -> dict[str, Any]:
    _keys(doc, "$", {"schema", "id", "title", "blocks"}, {"metadata", "citations", "assets"})
    if doc["schema"] != SCHEMA:
        raise _fail("$.schema", f"must be {SCHEMA}")
    if not isinstance(doc["id"], str) or not ID.fullmatch(doc["id"]):
        raise _fail("$.id", "lowercase id required")
    _text(doc["title"], "$.title", 300)
    if "metadata" in doc:
        _keys(doc["metadata"], "$.metadata", set(), {"authors", "lang", "summary"})
        authors = doc["metadata"].get("authors", [])
        if not isinstance(authors, list) or not all(isinstance(a, str) and a for a in authors):
            raise _fail("$.metadata.authors", "list of names")
        for key in ("lang", "summary"):
            if key in doc["metadata"]:
                _text(doc["metadata"][key], f"$.metadata.{key}", 2000)
    citations = doc.get("citations", {})
    if not isinstance(citations, dict):
        raise _fail("$.citations", "object required")
    for key, citation in citations.items():
        if not KEY.fullmatch(key):
            raise _fail(f"$.citations.{key}", "invalid citation key")
        _keys(citation, f"$.citations.{key}", {"noesis_claim_id"}, {"note", "figure_bundle"})
        _text(citation["noesis_claim_id"], f"$.citations.{key}.noesis_claim_id", 300)
    assets = doc.get("assets", {})
    if not isinstance(assets, dict):
        raise _fail("$.assets", "object required")
    for key, asset in assets.items():
        if not ID.fullmatch(key):
            raise _fail(f"$.assets.{key}", "invalid asset id")
        _keys(asset, f"$.assets.{key}", {"path", "sha256", "media_type"}, set())
        if not is_sha256(asset["sha256"]) or not isinstance(asset["path"], str) or ".." in asset["path"].split("/") \
                or asset["path"].startswith("/"):
            raise _fail(f"$.assets.{key}", "relative path and sha256 required")
    if not isinstance(doc["blocks"], list) or not doc["blocks"]:
        raise _fail("$.blocks", "non-empty list required")
    seen: set[str] = set()
    references: list[tuple[str, str]] = []

    def check(blocks: Any, path: str) -> None:
        if not isinstance(blocks, list):
            raise _fail(path, "list required")
        for index, block in enumerate(blocks):
            here = f"{path}[{index}]"
            if not isinstance(block, dict) or block.get("type") not in TYPES:
                raise _fail(here, f"type must be one of {sorted(TYPES)}")
            required, optional, roles = TYPES[block["type"]]
            _keys(block, here, {"id", "type", "role"} | required, optional)
            if not isinstance(block["id"], str) or not ID.fullmatch(block["id"]):
                raise _fail(f"{here}.id", "lowercase id required")
            if block["id"] in seen:
                raise _fail(f"{here}.id", f"duplicate block id {block['id']}")
            seen.add(block["id"])
            if block["role"] not in roles:
                raise _fail(f"{here}.role", f"a {block['type']} may only be {list(roles)}")
            for field in ("title", "text", "caption"):
                if field in block:
                    _text(block[field], f"{here}.{field}")
            if "items" in block and (not isinstance(block["items"], list) or not block["items"]
                                     or not all(isinstance(i, str) and i.strip() for i in block["items"])):
                raise _fail(f"{here}.items", "non-empty list of strings")
            for field in ("cites", "refs"):
                values = block.get(field, [])
                if not isinstance(values, list) or len(set(values)) != len(values) or \
                        not all(isinstance(v, str) for v in values):
                    raise _fail(f"{here}.{field}", "list of unique strings")
            for key in block.get("cites", []):
                if key not in citations:
                    raise _fail(f"{here}.cites", f"dangling citation {key}")
            if block["type"] == "quote" and not block["cites"]:
                raise _fail(f"{here}.cites", "a quote names its source")
            if "asset" in block and block["asset"] not in assets:
                raise _fail(f"{here}.asset", f"dangling asset {block['asset']}")
            references.extend((f"{here}.refs", r) for r in block.get("refs", []))
            if block["type"] == "section":
                check(block["children"], f"{here}.children")
    check(doc["blocks"], "$.blocks")
    for path, ref in references:
        if ref not in seen:
            raise _fail(path, f"dangling reference {ref}")
    return dict(doc)


def _ordered(value: Any, order: tuple[str, ...]) -> dict[str, Any]:
    return {key: value[key] for key in order if key in value}


def _canonical_block(block: dict[str, Any]) -> dict[str, Any]:
    out = _ordered(block, BLOCK_ORDER)
    if "children" in out:
        out["children"] = [_canonical_block(child) for child in out["children"]]
    return out


def canonical_doc(doc: dict[str, Any]) -> dict[str, Any]:
    out = _ordered(doc, TOP_ORDER)
    if "metadata" in out:
        out["metadata"] = _ordered(out["metadata"], ("authors", "lang", "summary"))
    if "citations" in out:
        out["citations"] = {k: _ordered(v, ("noesis_claim_id", "figure_bundle", "note"))
                            for k, v in sorted(out["citations"].items())}
    if "assets" in out:
        out["assets"] = {k: _ordered(v, ("path", "media_type", "sha256")) for k, v in sorted(out["assets"].items())}
    out["blocks"] = [_canonical_block(b) for b in out["blocks"]]
    return out


def parse(source: bytes | str) -> dict[str, Any]:
    try:
        doc = json.loads(source)
    except ValueError as exc:
        raise _fail("$", f"not JSON: {exc}") from None
    return validate(doc)


def serialize(doc: dict[str, Any]) -> bytes:
    validate(doc)
    return (json.dumps(canonical_doc(doc), indent=2, ensure_ascii=False) + "\n").encode()


@dataclass(frozen=True)
class BlockView:
    block: dict[str, Any]
    parent: str | None
    position: int


def index(doc: dict[str, Any]) -> dict[str, BlockView]:
    return {b["id"]: BlockView(b, parent, pos) for b, parent, pos in walk(doc["blocks"])}


def diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Semantic diff by block id: added, removed, moved, modified (with fields), role changes, and
    citations added and removed, both document-wide and per block."""
    a, b = index(before), index(after)
    common = a.keys() & b.keys()

    def rank(view: dict[str, BlockView], block_id: str) -> int:
        # Order among siblings present in both drafts: an insertion or deletion is not a move.
        parent = view[block_id].parent
        siblings = sorted((v.position, k) for k, v in view.items() if v.parent == parent and k in common)
        return [k for _, k in siblings].index(block_id)
    modified, roles, block_cites, moved = [], [], [], []
    for block_id in sorted(a.keys() & b.keys()):
        x, y = a[block_id].block, b[block_id].block
        fields = sorted(k for k in (set(x) | set(y)) - {"children"} if x.get(k) != y.get(k))
        if fields:
            modified.append({"id": block_id, "fields": fields})
        if x["role"] != y["role"]:
            roles.append({"id": block_id, "from": x["role"], "to": y["role"]})
        old, new = set(x.get("cites", [])), set(y.get("cites", []))
        if old != new:
            block_cites.append({"id": block_id, "added": sorted(new - old), "removed": sorted(old - new)})
        if a[block_id].parent != b[block_id].parent or rank(a, block_id) != rank(b, block_id):
            moved.append({"id": block_id, "from": [a[block_id].parent, a[block_id].position],
                          "to": [b[block_id].parent, b[block_id].position]})
    old_keys, new_keys = set(before.get("citations", {})), set(after.get("citations", {}))
    return {"added": sorted(b.keys() - a.keys()), "removed": sorted(a.keys() - b.keys()), "modified": modified,
            "moved": moved, "role_changes": roles, "block_citations": block_cites,
            "citations": {"added": sorted(new_keys - old_keys), "removed": sorted(old_keys - new_keys)}}
