"""Live Noesis citation binding and the stale-source release gate (COMPOSE-02).

``techne compose lock`` resolves every citation key to its Noesis evidence bundle. It stores each
bundle content-addressed under ``.compose/bundles/`` and writes ``citations.lock.json``: per key, the
claim id, bundle SHA-256, source revision id, claim status, as-of time, watermark and locator.

``techne compose audit`` re-resolves every citation against Noesis's current state. It flags a
contradicted claim, a retracted source, a silent edit (same claim, new revision), a claim Noesis no
longer has, and any ``cited_fact`` or ``quote`` block without a supported citation.

``techne compose build --release`` refuses to emit anything (``uncited_factual_block``,
``contradicted_claim_unresolved``, ``stale_source_revision``, ``retracted_source``,
``unverifiable_citation``) unless every finding is waived by a signed override receipt. The error
names the exact block id and locator. A release export carries the composition, the lock, every
evidence bundle and the override receipts. ``verify_export`` checks all of it offline: no network
and no Noesis or DuckDB instance.

An evidence bundle is ``noesis-evidence.v1`` JSON with ``{claim_id, status, source {uri,
revision_id, as_of}, locator, excerpt, watermark}``. This is the portable subset of a Noesis
answer bundle that a citation needs.
"""

import hashlib
import hmac
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from techne.compose.schema import parse, serialize, walk
from techne.contract import ContractError, atomic_write, canonical, closed, pretty, write_once

BUNDLE = "noesis-evidence.v1"
LOCK = "citations.lock.v1"
STATUSES = ("supported", "contradicted", "unverifiable", "retracted")
FACTUAL = ("cited_fact", "quote")
GATE_ORDER = ("uncited_factual_block", "contradicted_claim_unresolved", "retracted_source", "stale_source_revision",
              "unverifiable_citation", "unlocked_citation", "unverified_derived_figure")


class NoesisSource(Protocol):
    def resolve(self, claim_id: str) -> bytes | None: ...


class FixtureNoesis:
    """A directory of ``noesis-evidence.v1`` files named after the claim id (``/`` -> ``__``)."""

    def __init__(self, root: Path):
        self.root = root

    def resolve(self, claim_id: str) -> bytes | None:
        path = self.root / (claim_id.replace("/", "__") + ".json")
        return path.read_bytes() if path.is_file() else None


def parse_bundle(raw: bytes) -> dict[str, Any]:
    bundle = json.loads(raw)
    closed(bundle, "invalid_evidence_bundle", "bundle", {"schema", "claim_id", "status", "source", "locator", "excerpt",
                                                          "watermark"})
    closed(bundle["source"], "invalid_evidence_bundle", "bundle.source", {"uri", "revision_id", "as_of"})
    if bundle["schema"] != BUNDLE or bundle["status"] not in STATUSES or not isinstance(bundle["locator"], dict):
        raise ContractError("invalid_evidence_bundle", "schema/status/locator")
    return dict(bundle)


@dataclass
class Project:
    root: Path

    @property
    def source(self) -> Path:
        found = sorted(self.root.glob("*.composition.json"))
        if len(found) != 1:
            raise ContractError("composition_schema_error", "a project holds exactly one *.composition.json")
        return found[0]

    def doc(self) -> dict[str, Any]:
        return parse(self.source.read_bytes())

    @property
    def lock_path(self) -> Path:
        return self.root / "citations.lock.json"

    def bundle_path(self, sha256: str) -> Path:
        return self.root / ".compose" / "bundles" / f"{sha256}.json"

    def lock(self) -> dict[str, Any]:
        if not self.lock_path.exists():
            return {"schema": LOCK, "entries": {}}
        data = json.loads(self.lock_path.read_text())
        closed(data, "invalid_lock", "lock", {"schema", "entries"})
        return dict(data)

    def overrides(self) -> list[dict[str, Any]]:
        path = self.root / "citations.overrides.json"
        return list(json.loads(path.read_text())) if path.exists() else []


def _entry(raw: bytes) -> dict[str, Any]:
    bundle = parse_bundle(raw)
    return {"claim_id": bundle["claim_id"], "bundle_sha256": hashlib.sha256(raw).hexdigest(),
            "source_revision_id": bundle["source"]["revision_id"], "claim_status": bundle["status"],
            "as_of": bundle["source"]["as_of"], "watermark": bundle["watermark"], "locator": bundle["locator"]}


def lock(project: Project, noesis: NoesisSource) -> dict[str, Any]:
    """Pin every citation to its current Noesis bundle (content-addressed copy in the project)."""
    doc = project.doc()
    entries = {}
    for key, citation in sorted(doc.get("citations", {}).items()):
        raw = noesis.resolve(citation["noesis_claim_id"])
        if raw is None:
            raise ContractError("unverifiable_citation", f"{key}: Noesis has no bundle for {citation['noesis_claim_id']}")
        entry = _entry(raw)
        write_once(project.bundle_path(entry["bundle_sha256"]), raw)
        entries[key] = entry
    data = {"schema": LOCK, "entries": entries}
    atomic_write(project.lock_path, pretty(data))
    return data


def sign_override(block_id: str, code: str, reason: str, signer: str, key: bytes) -> dict[str, Any]:
    body = {"block_id": block_id, "code": code, "reason": reason, "signer": signer}
    return {**body, "signature": hmac.new(key, canonical(body), hashlib.sha256).hexdigest()}


def _valid_override(item: dict[str, Any], keys: dict[str, bytes]) -> bool:
    key = keys.get(str(item.get("signer")))
    if key is None or not isinstance(item.get("reason"), str) or not item["reason"].strip():
        return False
    expected = sign_override(item["block_id"], item["code"], item["reason"], item["signer"], key)["signature"]
    return hmac.compare_digest(expected, str(item.get("signature")))


def findings(doc: dict[str, Any], entries: dict[str, Any], current: dict[str, dict[str, Any] | None] | None) -> list[
        dict[str, Any]]:
    """Gate findings per factual block. ``current`` maps citation keys to Noesis's present bundle entry
    (``None`` if Noesis lost it); ``None`` means audit against the lock alone (offline)."""
    found = []
    for block, _, _ in walk(doc["blocks"]):
        if block["role"] not in FACTUAL:
            continue
        if not block.get("cites"):
            found.append({"code": "uncited_factual_block", "block_id": block["id"], "citation_key": None,
                          "locator": None, "detail": "a cited_fact needs a verified supporting citation"})
            continue
        for key in block["cites"]:
            locked = entries.get(key)
            if locked is None:
                found.append({"code": "unlocked_citation", "block_id": block["id"], "citation_key": key, "locator": None,
                              "detail": "run techne compose lock"})
                continue
            now = locked if current is None else current.get(key)
            if now is None:
                code, detail = "unverifiable_citation", "Noesis no longer resolves this claim"
            elif now["claim_status"] == "contradicted":
                code, detail = "contradicted_claim_unresolved", f"claim {now['claim_id']} is now contradicted"
            elif now["claim_status"] == "retracted":
                code, detail = "retracted_source", f"source revision {now['source_revision_id']} was retracted"
            elif now["claim_status"] == "unverifiable":
                code, detail = "unverifiable_citation", f"claim {now['claim_id']} is unverifiable"
            elif now["source_revision_id"] != locked["source_revision_id"] or now["bundle_sha256"] != locked["bundle_sha256"]:
                code, detail = "stale_source_revision", (f"locked {locked['source_revision_id']}, Noesis now has "
                                                         f"{now['source_revision_id']}")
            else:
                continue
            found.append({"code": code, "block_id": block["id"], "citation_key": key,
                          "locator": (now or locked)["locator"], "detail": detail})
    return sorted(found, key=lambda f: (GATE_ORDER.index(f["code"]), f["block_id"], f["citation_key"] or ""))


def figure_files(root: Path, doc: dict[str, Any], block: dict[str, Any]) -> tuple[Path, Path, Path | None]:
    """A derived figure's SVG, its ``.bundle.json`` sidecar and the run bundle copy under ``.compose/runs``."""
    svg = root / doc["assets"][block["asset"]]["path"]
    sidecar = Path(f"{svg}.bundle.json")
    run = None
    if sidecar.is_file():
        run_id = json.loads(sidecar.read_text()).get("run", {}).get("run_id", "")
        run = root / ".compose" / "runs" / f"{run_id}.json"
    return svg, sidecar, run


def figure_findings(doc: dict[str, Any], locate: Any) -> list[dict[str, Any]]:
    """SIM-04: every ``derived_figure`` must trace pixel-to-claim to a verified, converged run bundle."""
    from techne.sim.figures import trace_figure

    found = []
    for block, _, _ in walk(doc["blocks"]):
        if block["role"] != "derived_figure":
            continue
        svg, sidecar, run = locate(block)
        try:
            if not sidecar.is_file() or run is None or not run.is_file():
                raise ContractError("unverified_derived_figure", "no figure-bundle.v1 or run bundle beside the asset")
            bundle = json.loads(sidecar.read_text())
            if bundle.get("svg_sha256") != doc["assets"][block["asset"]]["sha256"]:
                raise ContractError("unverified_derived_figure", "asset digest differs from the figure bundle")
            trace_figure(svg.read_bytes(), bundle, json.loads(run.read_text()))
        except ContractError as exc:
            found.append({"code": "unverified_derived_figure", "block_id": block["id"], "citation_key": None,
                          "locator": None, "detail": f"{exc.code}: {exc.detail}"})
    return found


def audit(project: Project, noesis: NoesisSource) -> list[dict[str, Any]]:
    doc = project.doc()
    entries = project.lock()["entries"]
    current: dict[str, dict[str, Any] | None] = {}
    for key, citation in doc.get("citations", {}).items():
        raw = noesis.resolve(citation["noesis_claim_id"])
        current[key] = _entry(raw) if raw is not None else None
    found = findings(doc, entries, current) + figure_findings(doc, lambda b: figure_files(project.root, doc, b))
    return sorted(found, key=lambda f: (GATE_ORDER.index(f["code"]), f["block_id"], f["citation_key"] or ""))


def unwaived(found: list[dict[str, Any]], overrides: list[dict[str, Any]], keys: dict[str, bytes]) -> list[dict[str, Any]]:
    waived = {(o["block_id"], o["code"]) for o in overrides if _valid_override(o, keys)}
    return [f for f in found if (f["block_id"], f["code"]) not in waived]


def gate_error(blocking: list[dict[str, Any]]) -> ContractError:
    first = blocking[0]
    lines = [f"{f['code']} block={f['block_id']} citation={f['citation_key']} locator={json.dumps(f['locator'], sort_keys=True)}"
             f" ({f['detail']})" for f in blocking]
    return ContractError(first["code"], "\n".join(lines))


def release_gate(project: Project, noesis: NoesisSource, override_keys: dict[str, bytes]) -> list[dict[str, Any]]:
    """Raise on any unwaived finding; return the waived ones (recorded in the export)."""
    found = audit(project, noesis)
    blocking = unwaived(found, project.overrides(), override_keys)
    if blocking:
        raise gate_error(blocking)
    return found


def export_release(project: Project, noesis: NoesisSource, out: Path, override_keys: dict[str, bytes]) -> Path:
    """Gate, then write a self-verifying release export: composition, lock, bundles, overrides."""
    waived = release_gate(project, noesis, override_keys)
    doc = project.doc()
    entries = project.lock()["entries"]
    out.mkdir(parents=True, exist_ok=False)
    (out / "composition.json").write_bytes(serialize(doc))
    (out / "citations.lock.json").write_bytes(pretty({"schema": LOCK, "entries": entries}))
    for entry in entries.values():
        (out / "proofs").mkdir(exist_ok=True)
        (out / "proofs" / f"{entry['bundle_sha256']}.json").write_bytes(project.bundle_path(entry["bundle_sha256"]).read_bytes())
    (out / "citations.overrides.json").write_bytes(pretty(project.overrides()))
    for block, _, _ in walk(doc["blocks"]):
        if block["role"] == "derived_figure":
            svg, sidecar, run = figure_files(project.root, doc, block)
            target = out / "figures" / block["asset"]
            target.mkdir(parents=True, exist_ok=True)
            (target / "figure.svg").write_bytes(svg.read_bytes())
            (target / "figure-bundle.json").write_bytes(sidecar.read_bytes())
            assert run is not None
            (target / "run-bundle.json").write_bytes(run.read_bytes())
    (out / "waived.json").write_bytes(pretty(waived))
    return out


def verify_export(out: Path, override_keys: dict[str, bytes]) -> list[str]:
    """Offline: every proof matches its digest and its lock entry, and every factual block is supported
    by its locked proof or carries a valid signed override. Returns the problems (empty = verified)."""
    problems = []
    doc = parse((out / "composition.json").read_bytes())
    entries = json.loads((out / "citations.lock.json").read_text())["entries"]
    for key, entry in entries.items():
        path = out / "proofs" / f"{entry['bundle_sha256']}.json"
        if not path.is_file():
            problems.append(f"{key}: proof missing")
            continue
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != entry["bundle_sha256"]:
            problems.append(f"{key}: proof digest differs")
            continue
        if _entry(raw) != entry:
            problems.append(f"{key}: lock entry does not match its proof")
        if doc["citations"].get(key, {}).get("noesis_claim_id") != entry["claim_id"]:
            problems.append(f"{key}: proof is for another claim")
    overrides = json.loads((out / "citations.overrides.json").read_text())
    exported = figure_findings(doc, lambda b: (out / "figures" / b["asset"] / "figure.svg",
                                               out / "figures" / b["asset"] / "figure-bundle.json",
                                               out / "figures" / b["asset"] / "run-bundle.json"))
    for finding in unwaived(findings(doc, entries, None) + exported, overrides, override_keys):
        problems.append(f"{finding['code']} block={finding['block_id']}")
    return problems
