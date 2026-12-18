"""COMPOSE-04: MCP authoring bridge and visual inspection loop for Techne."""

import asyncio
import json
import shutil
import sys
from pathlib import Path

import pytest
from praxis.executors.outcomes import OutcomeStatus
from praxis.executors.protocol import ExecutionRequest
from praxis.kernel.proposals import parse_proposal
from praxis.kernel.spec import ProcessSpec
from praxis.workspaces.local import LocalWorkspaces

from praxis_harness.bridge import Connector
from praxis_harness.executor import AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall
from techne.compose.authoring import Authoring
from techne.compose.citations import FixtureNoesis, Project, lock
from techne.contract import ContractError

from compose_fixtures import project, write_evidence
from conftest import requires_bwrap

FIXTURES = Path(__file__).parent / "fixtures"
URL = "https://data.example/ports/" + "storage-capacity-panel-" * 5


def draft(tmp_path, workspace=None):
    noesis = tmp_path / "noesis"
    write_evidence(noesis, "claim/pass-through-042")
    write_evidence(noesis, "claim/perishables")
    write_evidence(noesis, "claim/storage-capacity", page=12)
    root = (workspace or tmp_path) / "essay"
    proj = Project(project(root))
    lock(proj, FixtureNoesis(noesis))
    return proj, noesis


def call(name, arguments, n):
    return ModelTurn(tool_calls=(ToolCall(f"c{n}", name, arguments),))


def compose(tool, arguments, n):
    return call("invoke_capability", {"server": "techne-compose", "tool": tool, "arguments": arguments}, n)


@requires_bwrap
def test_techne_pulls_a_claim_patches_fixes_an_audit_error_and_stages_a_valid_proposal(tmp_path):
    workspaces = LocalWorkspaces(tmp_path / "ws")
    handle = workspaces.create("p")
    workspace = workspaces.path_for(handle, "p")
    proj, noesis = draft(tmp_path, workspace)
    fixed = "Storage capacity at the twelve ports doubled after 2019, the period when pass-through fell."
    model = ScriptedModel([
        call("noesis_gateway", {"tool": "claim_get", "arguments": {"claim_id": "claim/storage-capacity"}}, 1),
        compose("inspect_outline", {}, 2),
        compose("patch_block", {"block_id": "open-1", "text": f"Storage capacity doubled since 2019 ({URL}).",
                                "cites": ["noesis:claim/storage"], "new_citations": {
                                    "noesis:claim/storage": "claim/storage-capacity"}}, 3),
        compose("patch_block", {"block_id": "fact-pass", "cites": []}, 4),        # stripping a citation: refused
        compose("audit_citations", {}, 5),
        compose("render_preview", {"page": 1}, 6),
        compose("stage_publication", {"key": "tariff-essay-v2"}, 7),             # not clean yet: refused
        compose("patch_block", {"block_id": "open-1", "text": fixed}, 8),
        compose("audit_citations", {}, 9),
        compose("stage_publication", {"key": "tariff-essay-v2"}, 10),
        ModelTurn(text="staged the revised essay for review")])
    connectors = {
        "noesis": Connector("noesis", "stdio", discovery="none",
                            command=(sys.executable, str(FIXTURES / "fake_noesis_claims.py"), str(noesis))),
        "techne-compose": Connector("techne-compose", "stdio", discovery="live", command=(
            sys.executable, "-m", "techne.compose.mcp", "--project", str(proj.root), "--workspace", str(workspace),
            "--noesis", str(noesis)))}
    grants = [{"resource": "executor", "actions": ["execute"], "scope": scope}
              for scope in ("mcp:noesis/claim_get", "mcp:techne-compose")]
    executor = AgentExecutor(workspaces, Fence(1), lambda request: model, connectors=connectors)
    request = ExecutionRequest("p", "a", ProcessSpec("revise the essay with the storage claim", "harness"),
                               handle.workspace_id, workspace, authority_json=json.dumps(grants))

    async def go():
        assert (await executor.start(request)).applied
        return await executor.collect_result("a")
    outcome = asyncio.run(go())
    assert outcome.status == OutcomeStatus.COMPLETED, outcome
    results = [json.loads(m["content"]) for m in model.calls[-1] if m["role"] == "tool"]
    claim, outline, patched, stripped, audit1, preview, early, _, audit2, staged = results
    assert claim["claim_id"] == "claim/storage-capacity" and claim["status"] == "supported"
    assert {b["id"] for b in outline["blocks"]} >= {"fact-pass", "open-1"}
    assert patched["audit_delta"] is None
    assert stripped["error"] == "audit_delta_required"
    assert [f["code"] for f in audit1["findings"]] == ["layout_overflow"] and audit1["findings"][0]["block_id"] == "open-1"
    assert audit1["newly_locked"] == ["noesis:claim/storage"]
    assert preview["overflow"] and (workspace / preview["path"]).read_text().count('stroke="red"') >= 1
    assert early["error"] == "unaudited_draft"
    assert audit2["clean"] is True
    raw = (workspace / staged["staged"]).read_text()
    proposal = parse_proposal(staged["staged"], raw)                          # accepted by Praxis's parser
    assert proposal.kind.value == "artifact_publish" and proposal.payload["media_type"] == "text/html"
    assert (workspace / proposal.payload["artifact_path"]).is_file()
    assert "Storage capacity at the twelve ports doubled" in (workspace / proposal.payload["artifact_path"]).read_text()
    from techne.compose.citations import verify_export
    assert verify_export(workspace / proposal.payload["metadata"]["release_export"], {}) == []
    fact = next(b for b in Authoring(proj.root, workspace, FixtureNoesis(noesis)).inspect_outline()["blocks"]
                if b["id"] == "fact-pass")
    assert fact["cites"] == ["noesis:claim/pass-through-042"] and fact["role"] == "cited_fact"   # never stripped


def test_downgrades_need_a_recorded_audit_delta_and_any_later_edit_needs_a_new_audit(tmp_path):
    proj, noesis = draft(tmp_path)
    authoring = Authoring(proj.root, tmp_path / "workspace", FixtureNoesis(noesis))
    with pytest.raises(ContractError) as caught:
        authoring.patch_block("fact-pass", role="author_thesis")
    assert caught.value.code == "audit_delta_required"
    result = authoring.patch_block("fact-pass", role="author_thesis", cites=[],
                                   audit_reason="the 42% figure is now framed as the author's estimate")
    assert result["audit_delta"]["role"] == ["cited_fact", "author_thesis"]
    assert result["audit_delta"]["removed_cites"] == ["noesis:claim/pass-through-042"]
    [delta] = [json.loads(line) for line in authoring.deltas.read_text().splitlines()]
    assert delta["composition_after_sha256"] == result["composition_sha256"]
    assert authoring.audit_citations()["clean"]
    authoring.patch_block("thesis", text="Consumers carry most of the cost of port tariffs.")
    with pytest.raises(ContractError) as caught:
        authoring.stage_publication("essay-v3")                 # audited bytes differ from the draft now
    assert caught.value.code == "unaudited_draft"
    write_evidence(noesis, "claim/perishables", status="contradicted", revision="rev-9")
    audit = authoring.audit_citations()
    assert not audit["clean"] and audit["findings"][0]["code"] == "contradicted_claim_unresolved"
    with pytest.raises(ContractError):
        authoring.stage_publication("essay-v3")
    shutil.rmtree(tmp_path / "workspace", ignore_errors=True)
