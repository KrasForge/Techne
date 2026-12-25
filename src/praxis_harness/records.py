"""Workspace records the kernel reads after verification: Effect proposals and evidence."""

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from praxis.kernel.proposals import PROPOSAL_PREFIX, ProposalError, parse_proposal

from praxis_harness.fence import Fence

EVIDENCE_PREFIX = ".praxis/evidence/"
STATUSES = ("supported", "partial", "unverifiable")
KEY = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")


class RecordError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def stage_effect(workspace: Path, fence: Fence, key: Any, kind: Any, target: Any, payload: Any) -> dict[str, Any]:
    """Write a ``praxis.effect-proposal`` v1 document (ADR 0001); Praxis stages it only after verification."""
    if not isinstance(key, str) or not KEY.fullmatch(key):
        raise RecordError("invalid_effect_key")
    relative = f"{PROPOSAL_PREFIX}{key}.json"
    raw = json.dumps({"schema": "praxis.effect-proposal", "schema_version": 1, "kind": kind, "target": target,
                      "payload": payload}, sort_keys=True)
    try:
        parse_proposal(relative, raw)  # the kernel's own validation, now rather than after the run
    except ProposalError as exc:
        raise RecordError(f"invalid_effect_proposal:{exc.reason}") from None
    fence.check()
    target_path = workspace / relative
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(raw)
    result: dict[str, Any] = {"staged": relative, "applies": "after verification and approval"}
    if isinstance(payload, dict) and isinstance(payload.get("metadata"), dict):
        gate = payload["metadata"].get("gate")
        if gate in ("effect_release", "modulo_gate"):
            result["gate"] = gate
    return result


def attach_evidence(workspace: Path, fence: Fence, statement: Any, locators: Any, status: Any = "supported",
                    bundle_path: Any = None) -> dict[str, Any]:
    """Record a claim with its exact citation locators (and optional evidence bundle) for verification."""
    if not isinstance(statement, str) or not statement.strip() or len(statement) > 4000:
        raise RecordError("invalid_statement")
    if not isinstance(locators, list) or not all(isinstance(x, str) and x for x in locators) or len(locators) > 64:
        raise RecordError("invalid_locators")
    if status not in STATUSES:
        raise RecordError("invalid_status")
    if status == "supported" and not locators and bundle_path is None:
        raise RecordError("supported_claim_needs_evidence")
    if bundle_path is not None:
        if not isinstance(bundle_path, str):
            raise RecordError("invalid_bundle_path")
        resolved = (workspace / bundle_path).resolve()
        if workspace.resolve() not in resolved.parents or not resolved.is_file():
            raise RecordError("bundle_not_in_workspace")
    record = {"schema": "praxis-harness.evidence", "schema_version": 1, "statement": statement,
              "locators": locators, "status": status, "bundle_path": bundle_path}
    raw = json.dumps(record, sort_keys=True)
    relative = f"{EVIDENCE_PREFIX}{hashlib.sha256(raw.encode()).hexdigest()[:24]}.json"
    fence.check()
    path = workspace / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw)
    return {"recorded": relative}


def evidence_records(workspace: Path, limit: int = 32 * 1024) -> dict[str, Any]:
    """What ``attach_evidence`` recorded, for a reviewer. What does not fit is counted, not dropped in silence."""
    records: list[dict[str, Any]] = []
    left_out = 0
    for path in sorted((workspace / EVIDENCE_PREFIX).glob("*.json")):
        try:
            raw = json.loads(path.read_text())
            record = {key: raw[key] for key in ("statement", "locators", "status")}
        except (OSError, ValueError, KeyError, TypeError):
            left_out += 1
            continue
        limit -= len(json.dumps(record))
        if limit < 0:
            left_out += 1
        else:
            records.append(record)
    return {"records": records, "left_out": left_out}
