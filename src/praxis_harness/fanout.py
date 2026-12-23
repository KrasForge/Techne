"""Subagent results as typed data, and the reducer that keeps a fan-out small (TECHNE-204).

A child process returns text. With an ``output_schema`` that text must be one JSON value the schema accepts;
otherwise the lead agent learns only that the lane was rejected and why. The reducer gives every lane an equal
share of ``FANOUT_BYTES``, and a larger answer goes to an artifact, so ten lanes add less than 8 KiB.
"""

import json
import re
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from praxis_harness.fence import Fence
from praxis_harness.spill import size, spill

FANOUT_BYTES = 6 * 1024
MAX_LANES = 10
MAX_SCHEMA = 16 * 1024
FENCED = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)
INSTRUCTION = "\n\nReply with one JSON value and nothing else. It must satisfy inputs.output_schema "\
              "and stay under 350 words."  # Praxis hands on the first 400 words of an answer


class OutputError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _references(schema: Any) -> bool:
    """Whether a schema points outside itself: nothing is ever fetched."""
    if isinstance(schema, dict):
        return any((k in ("$ref", "$dynamicRef") and not str(v).startswith("#")) or _references(v)
                   for k, v in schema.items())
    return isinstance(schema, list) and any(_references(v) for v in schema)


def validator(schema: Any) -> Draft202012Validator:
    if not isinstance(schema, dict) or size(schema) > MAX_SCHEMA or _references(schema):
        raise OutputError("invalid_output_schema")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise OutputError("invalid_output_schema") from None
    return Draft202012Validator(schema)


def parse_output(summary: str, checker: Draft202012Validator) -> Any:
    text = summary.strip()
    if fenced := FENCED.match(text):
        text = fenced[1]
    try:
        value = json.loads(text)
    except ValueError:
        raise OutputError("output_not_json") from None
    try:
        problem = next(checker.iter_errors(value), None)
    except Exception:  # e.g. a local $ref that does not exist
        raise OutputError("invalid_output_schema") from None
    if problem is not None:
        raise OutputError("output_schema_mismatch at " + "/".join(map(str, problem.absolute_path))[:80])
    return value


def reduce_lanes(replies: list[dict[str, Any]], workspace: Path, fence: Fence) -> dict[str, Any]:
    """Join the lanes' replies in order. ``ok`` lanes carry an output, the others a reason."""
    share = FANOUT_BYTES // max(len(replies), 1)
    lanes = []
    for number, reply in enumerate(replies):
        if "output" in reply:
            row = {"lane": number, "status": "ok", "child_id": reply["child_id"], "output": reply["output"]}
            if size(row) > share:
                row["output"] = spill(workspace, fence, reply["output"], limit=share - 120)
        else:
            row = {"lane": number, "status": "rejected", "reason": str(reply.get("error", "unknown"))[:200]}
        lanes.append(row)
    return {"lanes": lanes, "ok": sum(r["status"] == "ok" for r in lanes),
            "rejected": sum(r["status"] == "rejected" for r in lanes)}
