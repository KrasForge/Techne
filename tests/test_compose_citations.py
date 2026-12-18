"""COMPOSE-02: live Noesis citation binding and the stale-source gate."""

import json
import shutil
import socket

import pytest

from techne.cli import main
from techne.compose.citations import FixtureNoesis, Project, audit, export_release, lock, sign_override, verify_export
from techne.contract import ContractError

from compose_fixtures import doc, project, write_evidence

KEYS = {"editor@desk": b"override-key"}


def setup(tmp_path, document=None):
    noesis = tmp_path / "noesis"
    write_evidence(noesis, "claim/pass-through-042")
    write_evidence(noesis, "claim/perishables", page=9)
    proj = Project(project(tmp_path / "essay", document))
    lock(proj, FixtureNoesis(noesis))
    return proj, noesis


def test_a_clean_lock_releases_and_the_export_verifies_offline(tmp_path, monkeypatch):
    proj, noesis = setup(tmp_path)
    assert audit(proj, FixtureNoesis(noesis)) == []
    entries = proj.lock()["entries"]
    assert set(entries) == {"noesis:claim/pass-through-042", "noesis:claim/perishables"}
    assert entries["noesis:claim/perishables"]["claim_status"] == "supported"
    assert main(["compose", "build", str(proj.root), "--release", "--noesis", str(noesis),
                 "--out", str(tmp_path / "build")]) == 0
    shutil.copytree(tmp_path / "build" / "release", tmp_path / "release")   # the CLI puts the export in <out>/release

    def no_network(*args, **kwargs):
        raise AssertionError("offline verification must not touch the network")
    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    shutil.rmtree(noesis)                                        # no Noesis (and no DuckDB) at verification time
    assert verify_export(tmp_path / "release", {}) == []
    assert main(["compose", "verify-export", str(tmp_path / "release")]) == 0
    proof = next((tmp_path / "release" / "proofs").iterdir())
    proof.write_text(proof.read_text().replace("supported", "contradicted"))
    assert verify_export(tmp_path / "release", {}) != []


def test_a_contradicted_source_fails_the_release_naming_the_block_and_locator(tmp_path):
    proj, noesis = setup(tmp_path)
    write_evidence(noesis, "claim/perishables", status="contradicted", revision="rev-2", page=9)   # Noesis edit
    with pytest.raises(ContractError) as caught:
        export_release(proj, FixtureNoesis(noesis), tmp_path / "release", {})
    assert caught.value.code == "contradicted_claim_unresolved"
    assert "block=quote-1" in caught.value.detail and '"page": 9' in caught.value.detail
    assert not (tmp_path / "release").exists()                    # nothing emitted
    assert main(["compose", "build", str(proj.root), "--release", "--noesis", str(noesis),
                 "--out", str(tmp_path / "release")]) == 2


@pytest.mark.parametrize("change, code", [
    (dict(revision="rev-2"), "stale_source_revision"),          # a silent edit, still "supported"
    (dict(status="retracted"), "retracted_source"),
    (dict(status="unverifiable"), "unverifiable_citation"),
])
def test_silent_edits_and_retractions_are_caught_by_audit(tmp_path, change, code):
    proj, noesis = setup(tmp_path)
    write_evidence(noesis, "claim/pass-through-042", **change)
    [finding] = audit(proj, FixtureNoesis(noesis))
    assert (finding["code"], finding["block_id"], finding["citation_key"]) == (code, "fact-pass",
                                                                             "noesis:claim/pass-through-042")


def test_uncited_factual_blocks_need_a_signed_override(tmp_path):
    document = doc()
    document["blocks"][1]["children"].append({"id": "fact-2", "type": "paragraph", "role": "cited_fact",
                                              "text": "Storage capacity doubled since 2019."})
    proj, noesis = setup(tmp_path, document)
    with pytest.raises(ContractError) as caught:
        export_release(proj, FixtureNoesis(noesis), tmp_path / "r1", KEYS)
    assert caught.value.code == "uncited_factual_block" and "block=fact-2" in caught.value.detail
    forged = {**sign_override("fact-2", "uncited_factual_block", "common knowledge", "editor@desk", KEYS["editor@desk"]),
              "reason": "changed after signing"}
    (proj.root / "citations.overrides.json").write_text(json.dumps([forged]))
    with pytest.raises(ContractError):
        export_release(proj, FixtureNoesis(noesis), tmp_path / "r2", KEYS)
    receipt = sign_override("fact-2", "uncited_factual_block", "port authority figure, cited in print",
                            "editor@desk", KEYS["editor@desk"])
    (proj.root / "citations.overrides.json").write_text(json.dumps([receipt]))
    export_release(proj, FixtureNoesis(noesis), tmp_path / "r3", KEYS)
    assert verify_export(tmp_path / "r3", KEYS) == []
    assert verify_export(tmp_path / "r3", {}) == ["uncited_factual_block block=fact-2"]   # receipt is checked too
