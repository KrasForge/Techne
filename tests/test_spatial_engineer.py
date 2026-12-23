"""The spatial-engineer profile: its playbook, and an opt-in run against a real model and chora.

    PRAXIS_HARNESS_LIVE=1 CHORA_MCP_URL=http://127.0.0.1:8200/mcp CHORA_MANIFEST=lobby/blocked.json \
        CHORA_SCENARIO=lobby/scenario.json CHORA_OBSTACLE=crate ANTHROPIC_API_KEY=... \
        uv run pytest -m live tests/test_spatial_engineer.py -s

The obstacle has to break both the clearance and the evacuation check; Chora has such a layout in
examples/lobby. A model behind an OpenAI-compatible server is used instead of Anthropic's if
PRAXIS_HARNESS_LIVE_BASE_URL names one. For a chora with a login, also set CHORA_MCP_TOKEN and
CHORA_CA_FILE, CHORA_CLIENT_CERT and CHORA_CLIENT_KEY.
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
from praxis_harness.providers.openai_chat import OpenAIChatModel

from conftest import requires_bwrap

EXAMPLES = Path(__file__).parents[1] / "examples"
PLAYBOOK = EXAMPLES / "playbooks/spatial-engineer.md"
TOOLS = ("import_scene", "simulate_scenario", "analyze_topology_and_clearance", "diff_scenarios")
LARGEST_ANSWER = 2048
LIVE = ("PRAXIS_HARNESS_LIVE", "CHORA_MCP_URL", "CHORA_MANIFEST", "CHORA_SCENARIO", "CHORA_OBSTACLE")


def profile():
    """The commented profile of the example configuration, read as TOML."""
    text = (EXAMPLES / "worker.toml").read_text()
    blocks = re.findall(r"(?m)^# (\[(?:playbooks\.spatial-engineer|routing\.spatial-engineer|mcp\.chora)\](?:.*\n)"
                        r"(?:# \w+ = .*\n?)+)", text)
    return tomllib.loads("\n".join(block.replace("\n# ", "\n") for block in blocks))


def library():
    entry = profile()["playbooks"]["spatial-engineer"]
    return PlaybookLibrary.load([PlaybookEntry("spatial-engineer", PLAYBOOK, entry["sha256"], entry["version"])])


def run_profile(tmp_path, model, connector, task, monkeypatch, max_turns=40):
    """Runs the profile and returns the outcome with every call to chora and its answer."""
    calls = []
    call = Bridge._call

    async def recorded(self, server, tool, arguments):
        answer = await call(self, server, tool, arguments)
        calls.append((tool, arguments, answer))
        return answer

    monkeypatch.setattr(Bridge, "_call", recorded)
    workspaces = LocalWorkspaces(tmp_path / "ws")
    handle = workspaces.create("p")
    playbooks = library()
    executor = AgentExecutor(workspaces, Fence(1), lambda request: model, max_turns=max_turns, playbooks=playbooks,
                             connectors={"chora": connector})
    grants = [{"resource": "executor", "actions": ["execute"], "scope": f"mcp:chora/{tool}"} for tool in TOOLS]
    spec = ProcessSpec(task, "harness",
                       metadata={"harness": {"playbooks": [f"sha256:{digest}" for digest in playbooks.pinned]}})
    request = ExecutionRequest("p", "a", spec, handle.workspace_id, workspaces.path_for(handle, "p"),
                               authority_json=json.dumps(grants))

    async def go():
        assert (await executor.start(request)).applied
        return await executor.collect_result("a")

    return asyncio.run(go()), calls


def check_solved(outcome, calls, obstacle, scenario):
    assert outcome.status == OutcomeStatus.COMPLETED
    for tool, _, answer in calls:
        assert len(json.dumps(answer, separators=(",", ":"), ensure_ascii=False).encode()) < LARGEST_ANSWER, tool
    verdicts = [answer for tool, _, answer in calls if tool == "simulate_scenario" and answer.get("ok")]
    used = [arguments["scenario"] for tool, arguments, answer in calls if tool == "simulate_scenario" and answer.get("ok")]
    assert set(used) == {scenario}, "the limits are not the agent's to choose"
    status = [{check["name"]: check["status"] for check in verdict["checks"]} for verdict in verdicts]
    assert status[0]["min_clearance"] == status[0]["max_evacuation"] == "fail", "the layout has to break both checks"
    assert verdicts[-1]["approved"] is True and set(status[-1].values()) == {"pass"}
    edits = [edit for _, arguments, _ in calls for edit in arguments.get("edits") or []]
    assert edits and {(edit["op"], edit["id"]) for edit in edits} == {("move", obstacle)}


def test_the_pinned_playbook_names_the_tools_of_the_profile():
    text = PLAYBOOK.read_text()
    assert all(f"`{tool}`" in text for tool in TOOLS)
    assert len(library().pinned) == 1                      # the digest in the example is the one of the file
    found = profile()
    assert found["mcp"]["chora"]["discovery"] == "live"
    assert found["routing"]["spatial-engineer"]["models"]


@pytest.mark.live
@requires_bwrap
@pytest.mark.skipif(not all(os.environ.get(name) for name in LIVE), reason=f"set {', '.join(LIVE)}")
def test_a_real_model_moves_the_obstacle_until_both_checks_pass(tmp_path, monkeypatch):
    env = os.environ
    name = env.get("PRAXIS_HARNESS_LIVE_MODEL", "claude-sonnet-5-5")
    if base_url := env.get("PRAXIS_HARNESS_LIVE_BASE_URL"):
        model = OpenAIChatModel(name, None, base_url=base_url, max_tokens_field="max_tokens", max_tokens=8192)
    else:
        model = AnthropicModel(name, env["ANTHROPIC_API_KEY"], max_tokens=4096)
    connector = Connector("chora", "http", url=env["CHORA_MCP_URL"], bearer=env.get("CHORA_MCP_TOKEN"),
                          discovery="live", ca_file=env.get("CHORA_CA_FILE"),
                          client_certfile=env.get("CHORA_CLIENT_CERT"), client_keyfile=env.get("CHORA_CLIENT_KEY"))
    task = (f"The layout {env['CHORA_MANIFEST']} fails the checks of the scenario {env['CHORA_SCENARIO']}. "
            f"Make it pass. You may move the obstacle {env['CHORA_OBSTACLE']} and nothing else.")
    outcome, calls = run_profile(tmp_path, model, connector, task, monkeypatch)
    for tool, arguments, answer in calls:
        print(tool, json.dumps(arguments), json.dumps(answer))
    check_solved(outcome, calls, env["CHORA_OBSTACLE"], env["CHORA_SCENARIO"])
