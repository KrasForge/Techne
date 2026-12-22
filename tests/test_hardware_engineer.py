"""The hardware-engineer profile: its playbook, and an opt-in run against a real model and morphe-mcp.

    PRAXIS_HARNESS_LIVE=1 ANTHROPIC_API_KEY=... MORPHE_MCP_URL=http://127.0.0.1:8250/mcp MORPHE_MCP_TOKEN=... \
        MORPHE_PROJECT=<project with a seeded collision> uv run pytest -m live tests/test_hardware_engineer.py -s
"""

import asyncio
import json
import os
import re
import tomllib
from pathlib import Path

import pytest
from praxis.executors.outcomes import OutcomeStatus
from praxis.executors.protocol import ExecutionRequest
from praxis.kernel.spec import ProcessSpec
from praxis.workspaces.local import LocalWorkspaces

from praxis_harness.bridge import Bridge, Connector
from praxis_harness.executor import AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.playbooks import PlaybookEntry, PlaybookLibrary
from praxis_harness.providers.anthropic import AnthropicModel

from conftest import requires_bwrap

EXAMPLES = Path(__file__).parents[1] / "examples"
PLAYBOOK = EXAMPLES / "playbooks/hardware-engineer.md"
TOOLS = ("build_parametric_cad", "check_assembly_interference", "render_orthographic_views", "run_eda_checks",
         "audit_bom")
LIVE = ("PRAXIS_HARNESS_LIVE", "ANTHROPIC_API_KEY", "MORPHE_MCP_URL", "MORPHE_MCP_TOKEN", "MORPHE_PROJECT")


def profile():
    """The commented profile of the example configuration, read as TOML."""
    text = (EXAMPLES / "worker.toml").read_text()
    blocks = re.findall(r"(?m)^# (\[(?:playbooks\.hardware-engineer|routing\.hardware-engineer|mcp\.morphe)\](?:.*\n)"
                        r"(?:# \w+ = .*\n?)+)", text)
    return tomllib.loads("\n".join(block.replace("\n# ", "\n") for block in blocks))


def library():
    entry = profile()["playbooks"]["hardware-engineer"]
    return PlaybookLibrary.load([PlaybookEntry("hardware-engineer", PLAYBOOK, entry["sha256"], entry["version"])])


def run_profile(tmp_path, model, url, token, project, monkeypatch, max_turns=30):
    """Runs the profile and returns the outcome with every call to morphe and its answer."""
    calls = []
    invoke = Bridge.invoke

    async def recorded(self, server, tool, arguments):
        answer = await invoke(self, server, tool, arguments)
        calls.append((tool, arguments, answer))
        return answer

    monkeypatch.setattr(Bridge, "invoke", recorded)
    workspaces = LocalWorkspaces(tmp_path / "ws")
    handle = workspaces.create("p")
    playbooks = library()
    executor = AgentExecutor(workspaces, Fence(1), lambda request: model, max_turns=max_turns, playbooks=playbooks,
                             connectors={"morphe": Connector("morphe", "http", url=url, bearer=token, discovery="live")})
    grants = [{"resource": "executor", "actions": ["execute"], "scope": f"mcp:morphe/{tool}"} for tool in TOOLS]
    spec = ProcessSpec(f"The enclosure of the project {project} collides with a connector. Resolve it.", "harness",
                       metadata={"harness": {"playbooks": [f"sha256:{digest}" for digest in playbooks.pinned]}})
    request = ExecutionRequest("p", "a", spec, handle.workspace_id, workspaces.path_for(handle, "p"),
                               authority_json=json.dumps(grants))

    async def go():
        assert (await executor.start(request)).applied
        return await executor.collect_result("a")

    return asyncio.run(go()), calls


def check_resolved(outcome, calls):
    assert outcome.status == OutcomeStatus.COMPLETED
    checks = [answer for tool, _, answer in calls if tool == "check_assembly_interference"]
    assert checks[0]["status"] == "FAIL", "the project has no seeded collision"
    assert checks[-1]["status"] == "PASS"
    for tool in TOOLS[:3]:
        assert 1 <= sum(name == tool for name, _, _ in calls) <= 3, tool
    last = [answer for tool, _, answer in calls if tool == "build_parametric_cad"][-1]
    assert checks[-1]["candidate"] == last["candidate"]


def test_the_pinned_playbook_names_the_tools_of_the_profile():
    text = PLAYBOOK.read_text()
    assert all(f"`{tool}`" in text for tool in (*TOOLS, "verify_and_pack_fabrication"))
    assert len(library().pinned) == 1                      # the digest in the example is the one of the file
    found = profile()
    assert found["mcp"]["morphe"]["discovery"] == "live"
    assert found["routing"]["hardware-engineer"]["models"]


@pytest.mark.live
@requires_bwrap
@pytest.mark.skipif(not all(os.environ.get(name) for name in LIVE), reason=f"set {', '.join(LIVE)}")
def test_a_real_model_resolves_the_collision_in_three_turns(tmp_path, monkeypatch):
    model = AnthropicModel(os.environ.get("PRAXIS_HARNESS_LIVE_MODEL", "claude-sonnet-5-5"),
                           os.environ["ANTHROPIC_API_KEY"], max_tokens=4096)
    outcome, calls = run_profile(tmp_path, model, os.environ["MORPHE_MCP_URL"], os.environ["MORPHE_MCP_TOKEN"],
                                 os.environ["MORPHE_PROJECT"], monkeypatch)
    for tool, arguments, answer in calls:
        print(tool, json.dumps(arguments), answer.get("status"))
    check_resolved(outcome, calls)
