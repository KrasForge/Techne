"""COMPOSE-03: deterministic multi-target build pipeline."""

import io
import json
import shutil

import pytest
from pypdf import PdfReader

from techne.cli import main
from techne.compose.build import build, tree_digest
from techne.compose.citations import FixtureNoesis, Project, lock
from techne.contract import ContractError

from compose_fixtures import FIGURE_SVG, doc, project, write_evidence


def locked_project(root):
    write_evidence(root / "noesis", "claim/pass-through-042")
    write_evidence(root / "noesis", "claim/perishables")
    proj = Project(project(root / "essay"))
    lock(proj, FixtureNoesis(root / "noesis"))
    return proj


def test_the_same_project_built_twice_in_separate_directories_is_byte_identical(tmp_path):
    first = locked_project(tmp_path / "a")
    second = locked_project(tmp_path / "b")
    one = build(first, tmp_path / "a" / "build", use_cache=False)
    two = build(second, tmp_path / "b" / "build", use_cache=False)
    for target in ("pdf", "html", "deck", "av"):
        assert one["targets"][target]["tree_sha256"] == two["targets"][target]["tree_sha256"]
        assert tree_digest(tmp_path / "a" / "build" / target)[0] == tree_digest(tmp_path / "b" / "build" / target)[0]
    pdf = PdfReader(io.BytesIO((tmp_path / "a" / "build" / "pdf" / "document.pdf").read_bytes()))
    text = pdf.pages[0].extract_text()
    assert "Who Pays for Port Tariffs?" in text and "[1]" in text and "References" in "".join(
        p.extract_text() for p in pdf.pages)
    page = (tmp_path / "a" / "build" / "html" / "index.html").read_text()
    assert FIGURE_SVG.decode().strip() in page and 'data-role="cited_fact"' in page and 'id="citations"' in page
    inspector = json.loads((tmp_path / "a" / "build" / "html" / "citations.json").read_text())
    assert inspector["noesis:claim/perishables"]["lock"]["claim_status"] == "supported"
    timeline = json.loads((tmp_path / "a" / "build" / "av" / "timeline.json").read_text())
    visual = [c for c in timeline["cues"] if c["track"] == "visual"]
    assert visual[0]["asset_sha256"] == doc()["assets"]["fig-pass-through"]["sha256"]
    again = build(first, tmp_path / "a" / "build")                  # cached second build: same bytes
    assert again["targets"]["pdf"]["tree_sha256"] == one["targets"]["pdf"]["tree_sha256"]


def test_a_missing_figure_fails_before_touching_the_canonical_build_directory(tmp_path):
    proj = locked_project(tmp_path)
    out = tmp_path / "build"
    build(proj, out)
    before = tree_digest(out)
    (proj.root / "figures" / "pass-through.svg").unlink()
    with pytest.raises(ContractError) as caught:
        build(proj, out)
    assert caught.value.code == "missing_asset_digest" and "fig-pass-through" in caught.value.detail
    assert tree_digest(out) == before                                # canonical output untouched
    assert not [p for p in out.iterdir() if p.name.startswith(".staging")]
    fresh = tmp_path / "fresh"
    with pytest.raises(ContractError):
        build(proj, fresh, ("pdf",))
    assert not (fresh / "pdf").exists()                               # no partial output anywhere


def test_edited_assets_external_figures_and_nondeterminism_are_refused(tmp_path, monkeypatch):
    proj = locked_project(tmp_path)
    figure = proj.root / "figures" / "pass-through.svg"
    figure.write_bytes(FIGURE_SVG.replace(b"#4a6fa5", b"#ff0000"))
    with pytest.raises(ContractError) as caught:
        build(proj, tmp_path / "out")
    assert caught.value.code == "missing_asset_digest"
    tracking = FIGURE_SVG.replace(b"</svg>", b'<image href="https://cdn.example/pixel.png"/></svg>')
    document = doc()
    import hashlib
    document["assets"]["fig-pass-through"]["sha256"] = hashlib.sha256(tracking).hexdigest()
    shutil.rmtree(proj.root)
    proj = Project(project(proj.root, document))
    (proj.root / "figures" / "pass-through.svg").write_bytes(tracking)
    with pytest.raises(ContractError) as caught:
        build(proj, tmp_path / "out")
    assert caught.value.code == "unverified_figure"

    import itertools

    from techne.compose import build as module
    counter = itertools.count()
    original = module.build_av

    def clocked(doc_, assets, lock_, out):                  # a target that embeds a changing value
        original(doc_, assets, lock_, out)
        (out / "built-at.txt").write_text(str(next(counter)))
    monkeypatch.setitem(module.BUILDERS, "av", clocked)
    figure_ok = locked_project(tmp_path / "det")
    with pytest.raises(ContractError) as caught:
        build(figure_ok, tmp_path / "det" / "out", ("pdf", "av"), use_cache=False)
    assert caught.value.code == "non_reproducible_artifact"
    assert not (tmp_path / "det" / "out" / "pdf").exists()            # the good target didn't land either


def test_release_build_runs_the_citation_gate_first(tmp_path):
    proj = locked_project(tmp_path)
    write_evidence(tmp_path / "noesis", "claim/perishables", status="contradicted", revision="rev-2")
    assert main(["compose", "build", str(proj.root), "--release", "--noesis", str(tmp_path / "noesis"),
                 "--out", str(tmp_path / "out")]) == 2
    assert not (tmp_path / "out").exists()
    write_evidence(tmp_path / "noesis", "claim/perishables")
    assert main(["compose", "build", str(proj.root), "--release", "--noesis", str(tmp_path / "noesis"),
                 "--out", str(tmp_path / "out"), "--targets", "pdf,html"]) == 0
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["build-manifest.json", "html", "pdf", "release"]
