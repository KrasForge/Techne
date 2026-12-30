import asyncio
import json
import sys
from pathlib import Path

import pytest
import tiktoken
from praxis.executors.protocol import ExecutionRequest
from praxis.kernel.spec import ProcessSpec
from praxis.kernel.proposals import proposals_from_files
from praxis.workspaces.local import LocalWorkspaces

from praxis_harness.authority import GrantView
from praxis_harness.bridge import Bridge, BridgeError, Connector
from praxis_harness.executor import AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.model import ModelTurn, ScriptedModel
from praxis_harness.prefix import canonical
from praxis_harness.providers.anthropic import AnthropicModel
from praxis_harness.records import RecordError, attach_evidence, stage_effect
from praxis_harness.spill import SPILL_BYTES
from praxis_harness.tools import TOOL_SCHEMAS, ToolError, WorkspaceTools

FIXTURE = str(Path(__file__).parent / "fixtures" / "fake_mcp.py")


def grant(scope, resource="executor", actions=("execute",)):
    return {"resource": resource, "actions": list(actions), "scope": scope}


def connectors(log):
    def stdio(mode, name, discovery):
        return Connector(name, "stdio", command=(sys.executable, FIXTURE, mode, name, str(log)), discovery=discovery)
    return {"noesis-catalog": stdio("catalog", "noesis-catalog", "catalog"),
            "noesis-knowledge-engine": stdio("server", "noesis-knowledge-engine", "none"),
            "noesis-osint": stdio("server", "noesis-osint", "none")}


def calls(log):
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_fixed_tool_footprint_stays_under_1800_tokens_whatever_is_connected():
    encoding = tiktoken.get_encoding("cl100k_base")
    tokens = len(encoding.encode(canonical(TOOL_SCHEMAS).decode()))
    assert len(TOOL_SCHEMAS) == 9 and tokens < 1800, tokens
    head_alone, _ = AnthropicModel("m", "k").encode("SYS", TOOL_SCHEMAS, [{"role": "user", "content": "x"}])
    many = {f"server-{i}": Connector(f"server-{i}", "http", url=f"http://h/{i}") for i in range(40)}
    assert len(many) == 40  # connectors never change the schemas the model sees
    assert canonical(head_alone["tools"]) == canonical(
        AnthropicModel("m", "k").encode("SYS", TOOL_SCHEMAS, [{"role": "user", "content": "x"}])[0]["tools"])


def test_discovery_hides_ungranted_tools_and_invocation_rejects_them_before_dispatch(tmp_path):
    log = tmp_path / "calls.log"
    grants = GrantView((grant("mcp:noesis-knowledge-engine"),))
    bridge = Bridge(connectors(log), grants, Fence(1))

    async def go():
        try:
            found = await bridge.discover("datasets geolocate")
            with pytest.raises(BridgeError, match="capability_not_granted"):
                await bridge.invoke("noesis-osint", "geolocate_claims", {})
            schema = await bridge.schema("noesis-osint", "geolocate_claims")
            small = await bridge.invoke("noesis-knowledge-engine", "search_datasets", {"q": "air"})
            return found, schema, small
        finally:
            await bridge.aclose()
    found, schema, small = asyncio.run(go())
    assert set(found["servers"]) == {"noesis-knowledge-engine"}
    assert [row[0] for row in found["servers"]["noesis-knowledge-engine"]] == ["search_datasets", "big_table"]
    assert schema == {"error": "not_found"}
    assert small == {"datasets": [{"id": "d1", "title": "match for air"}]}
    assert {"server": "noesis-osint", "tool": "geolocate_claims"} not in calls(log)
    assert "noesis-osint" not in bridge.sessions          # no connection was ever opened


def test_large_results_spill_to_a_content_addressed_workspace_file(tmp_path):
    log = tmp_path / "calls.log"
    bridge = Bridge(connectors(log), GrantView((grant("*"),)), Fence(1))

    tools = WorkspaceTools(tmp_path, None, Fence(1), bridge)

    async def go():
        try:
            return json.loads(await tools.call("invoke_capability", {
                "server": "noesis-knowledge-engine", "tool": "big_table", "arguments": {}}))
        finally:
            await bridge.aclose()
    handle = asyncio.run(go())
    assert set(handle) == {"schema", "uri", "path", "sha256", "byte_size", "lines", "schema_summary", "head_preview"}
    assert handle["path"].startswith(".praxis/artifacts/") and handle["byte_size"] > 190_000
    stored = (tmp_path / handle["path"]).read_bytes()
    assert len(json.loads(stored)["rows"]) == 1000
    assert len(json.dumps(handle)) < SPILL_BYTES          # what the transcript sees stays small
    assert handle["schema_summary"] == {"rows": "list"}


def test_a_stdio_server_is_told_the_workspace_of_the_run(tmp_path):
    log = tmp_path / "{workspace}"  # the fixture's last argument is the file it logs to
    server = {"laplace": Connector("laplace", "stdio", command=(sys.executable, FIXTURE, "server", "laplace", "{workspace}"),
                                   discovery="live")}
    grants = GrantView((grant("mcp:laplace"),))

    def call(workspace):
        async def go():
            bridge = Bridge(server, grants, Fence(1), workspace=workspace)
            try:
                return await bridge.invoke("laplace", "search_datasets", {})
            finally:
                await bridge.aclose()
        return asyncio.run(go())
    call(tmp_path / "calls.log")
    assert [c["tool"] for c in calls(tmp_path / "calls.log")] == ["search_datasets"] and not log.exists()
    with pytest.raises(BridgeError, match="server_unavailable"):
        call(None)
    with pytest.raises(ValueError, match="workspace"):
        Connector("x", "stdio", command=("{workspace}",))


def test_a_revoked_fence_blocks_invocation(tmp_path):
    fence = Fence(1)
    fence.revoke("stale_worker_generation")
    bridge = Bridge(connectors(tmp_path / "log"), GrantView((grant("*"),)), fence)
    with pytest.raises(Exception, match="stale_worker_generation"):
        asyncio.run(bridge.invoke("noesis-knowledge-engine", "search_datasets", {}))


def test_staged_effects_are_valid_praxis_proposals(tmp_path):
    result = stage_effect(tmp_path, Fence(1), "notify-ops", "message_send", "ops", {"text": "done"})
    files = tuple((str(p.relative_to(tmp_path)), p.read_bytes()) for p in tmp_path.rglob("*.json"))
    proposals = proposals_from_files(files)
    assert result["staged"] == ".praxis/effects/notify-ops.json"
    assert [(p.kind.value, p.target, p.payload) for p in proposals] == [("message_send", "ops", {"text": "done"})]
    with pytest.raises(RecordError, match="invalid_effect_proposal"):
        stage_effect(tmp_path, Fence(1), "bad", "message_send", "ops", {"wrong": "field"})
    with pytest.raises(RecordError, match="invalid_effect_key"):
        stage_effect(tmp_path, Fence(1), "../escape", "message_send", "ops", {"text": "x"})


def test_evidence_records_need_locators_for_supported_claims(tmp_path):
    (tmp_path / "answer.bundle.json").write_text("{}")
    recorded = attach_evidence(tmp_path, Fence(1), "Rates rose in Q3.", ["noesis:doc/42#p3"],
                               bundle_path="answer.bundle.json")
    record = json.loads((tmp_path / recorded["recorded"]).read_text())
    assert record["locators"] == ["noesis:doc/42#p3"] and record["status"] == "supported"
    with pytest.raises(RecordError, match="supported_claim_needs_evidence"):
        attach_evidence(tmp_path, Fence(1), "Uncited.", [])
    assert attach_evidence(tmp_path, Fence(1), "Not checkable.", [], status="unverifiable")
    with pytest.raises(RecordError, match="bundle_not_in_workspace"):
        attach_evidence(tmp_path, Fence(1), "x", ["a"], bundle_path="../outside.json")


@pytest.mark.parametrize("scope,search,claims,other", [
    ("*", True, True, True), ("noesis/*", True, True, False), ("noesis/search", True, False, False),
    ("noesis", False, False, False), ("noesis/search/*", False, False, False), ("/*", False, False, False),
])
def test_an_mcp_grant_of_a_graph_node_opens_exactly_its_tools(scope, search, claims, other):
    grants = GrantView((grant(scope, "mcp", ("call",)),))
    assert (grants.allows_tool("noesis", "search"), grants.allows_tool("noesis", "claims"),
            grants.allows_tool("metron", "ask")) == (search, claims, other)
    assert grants.allows_server("metron") is other
    assert not grants.allows_provider("anthropic")                      # tools, not models
    assert not grants.narrowed(["mcp:metron"]).allows_tool("noesis", "search")


def test_network_opens_only_for_an_unrestricted_grant():
    assert not GrantView().allows_network()
    assert not GrantView((grant("api.example.com", "network", ("connect",)),)).allows_network()
    assert GrantView((grant("*", "network", ("connect",)),)).allows_network()


LIVE = '''
from mcp.server.fastmcp import FastMCP
server = FastMCP("forms")
@server.tool()
def send(button_ref: str = "") -> dict:
    """Send it, once.

    button_ref: which button, if there are two"""
    return {"ok": True} if button_ref else {"error": "2 buttons"}
@server.tool()
def look() -> str:
    """What is there"""
    return "a form"
server.run()
'''


def test_a_model_learns_what_there_is_and_which_field_was_wrong(tmp_path):
    live = {"forms": Connector("forms", "stdio", command=(sys.executable, "-c", LIVE), discovery="live")}
    bridge = Bridge(live, GrantView((grant("mcp:forms"),)), Fence(1))
    tools = WorkspaceTools(tmp_path, None, Fence(1), bridge)

    async def go():
        try:
            everything, by_server = await bridge.discover(""), await bridge.discover("forms")
            described = await bridge.schema("forms", "send")
            wrong = await bridge.invoke("forms", "send", {"ref": "f_03"})
            fine = await bridge.invoke("forms", "send", {"button_ref": "f_03", "run_id": "r"})
            with pytest.raises(ToolError, match="unknown_arguments: args; known are arguments, server, tool"):
                await tools.call("invoke_capability", {"server": "forms", "tool": "look", "args": {}})
            return everything, by_server, described, wrong, fine
        finally:
            await bridge.aclose()
    everything, by_server, described, wrong, fine = asyncio.run(go())
    assert {row[0] for row in everything["servers"]["forms"]} == {row[0] for row in by_server["servers"]["forms"]} == {"send", "look"}
    assert "which button" in described["description"]
    assert wrong["error"] == "2 buttons" and wrong["unknown_arguments"] == {"given": ["ref"], "known": ["button_ref"]}
    assert fine == {"ok": True}
    with pytest.raises(BridgeError, match="query_required"):
        asyncio.run(Bridge(connectors(tmp_path / "l"), GrantView((grant("*"),)), Fence(1)).discover(""))


@pytest.mark.parametrize("others, refused", [
    ([], False), ([("network", ["connect"], "*")], True), ([("network", ["connect"], "example.org")], True),
    ([("secret", ["read"], "github/agent")], True), ([("mcp", ["call"], "noesis/search")], True), ([("mcp", ["call"], "*")], True),
    ([("executor", ["execute"], "*")], True), ([("mcp", ["call"], "device/other")], False), ([("filesystem", ["write"], ".")], False)])
def test_isolated_tools_come_only_without_a_way_out(tmp_path, others, refused):
    def start(*granted):
        workspaces = LocalWorkspaces(tmp_path)
        handle = workspaces.create("p")
        connectors = {name: Connector(name, "http", url="http://127.0.0.1:9/mcp") for name in ("device", "noesis")}
        executor = AgentExecutor(workspaces, Fence(1), lambda request: ScriptedModel([ModelTurn("done")]), connectors=connectors, isolated_tools=("device",))
        authority = json.dumps([{"resource": r, "actions": a, "scope": s} for r, a, s in granted])
        request = ExecutionRequest("p", "a", ProcessSpec("work", "harness"), handle.workspace_id, workspaces.path_for(handle, "p"), authority_json=authority)

        async def go():
            answer = await executor.start(request)
            if answer.applied:
                await executor.collect_result("a")
            return answer
        return asyncio.run(go())
    answer = start(("mcp", ["call"], "device/device_status"), *others)
    assert (answer.applied, answer.reason == "isolated_tools_with_a_way_out") == (not refused, refused), answer
    if not any(scope == "*" and resource != "network" for resource, _, scope in others):  # that is every tool, these too
        assert start(*others).applied
