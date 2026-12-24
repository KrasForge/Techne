"""The simulation missions against a real Chora (KrasForge/Chora, version 2), with a scripted model.

    chora serve --workspace <a copy of Chora's examples> --port 8200
    PRAXIS_HARNESS_LIVE=1 CHORA_MCP_URL=http://127.0.0.1:8200/mcp CHORA_WORKSPACE=<that copy> \
        uv run pytest -m live tests/test_sim_system.py -s

The model follows the playbook step by step and decides from Chora's answers alone, as an agent has to. So the
test shows that the answers are enough, not that a language model does well.
"""

import asyncio
import json
import os
from pathlib import Path

import pytest
from praxis.executors.outcomes import OutcomeStatus
from praxis.executors.protocol import ExecutionRequest
from praxis.kernel.spec import ProcessSpec
from praxis.workspaces.local import LocalWorkspaces

from praxis_harness.bridge import Connector
from praxis_harness.executor import AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.model import ModelTurn, ToolCall
from praxis_harness.profiles import ProfileLibrary

from conftest import requires_bwrap

PROFILES = ProfileLibrary.load(Path(__file__).parents[1] / "profiles")
LIVE = ("PRAXIS_HARNESS_LIVE", "CHORA_MCP_URL", "CHORA_WORKSPACE")
SPEC = {"schema": "chora.sweep-v2", "seeds": {"first": 0, "count": 200}, "window": 60}


def run_mission(tmp_path, name, script):
    """``script`` is a generator: it yields a tool with its arguments and gets the answer, and returns the report."""
    answers, steps = [], script()

    class Agent:
        def prime(self, system, tools, messages):
            return ""

        async def complete(self, system, tools, messages):
            assert PROFILES.profiles[name].playbook.text in system
            try:
                if not answers:
                    tool, arguments = next(steps)
                else:
                    tool, arguments = steps.send(json.loads(messages[-1]["content"]))
            except StopIteration as end:
                return ModelTurn(text=end.value)
            answers.append(tool)
            return ModelTurn(tool_calls=(ToolCall(f"c{len(answers)}", "invoke_capability",
                                                  {"server": "chora", "tool": tool, "arguments": arguments}),))

    profile = PROFILES.profiles[name]
    workspaces = LocalWorkspaces(tmp_path / "ws")
    handle = workspaces.create("p")
    connector = Connector("chora", "http", url=os.environ["CHORA_MCP_URL"], bearer=os.environ.get("CHORA_MCP_TOKEN"), discovery="live")
    executor = AgentExecutor(workspaces, Fence(1), lambda request: Agent(), profiles=PROFILES, connectors={"chora": connector})
    spec = ProcessSpec("simulate", "harness", metadata={"harness": {"profile": name}})
    request = ExecutionRequest("p", "a", spec, handle.workspace_id, workspaces.path_for(handle, "p"),
                               authority_json=json.dumps(profile.capabilities()))

    async def go():
        control = await executor.start(request)
        assert control.applied, control.reason
        return await executor.collect_result("a")

    outcome = asyncio.run(go())
    assert outcome.status == OutcomeStatus.COMPLETED, outcome
    return answers


def card(answer):
    return json.loads((Path(os.environ["CHORA_WORKSPACE"]) / answer["card"] / "card.json").read_text())


@pytest.mark.live
@requires_bwrap
@pytest.mark.skipif(not all(os.environ.get(name) for name in LIVE), reason=f"set {', '.join(LIVE)}")
def test_sim_system_goes_from_a_drawing_to_the_tipping_point_and_a_card(tmp_path):
    seen = {}
    limit = {"invariants": [{"name": "no flood", "value": "water", "max": 35}]}

    def script():
        checked = yield "chora_validate_model", {"model_uri": "sketches/bathtub.json", "changes": limit}
        assert checked["approved"] and checked["read_as"]["water"] == "stock"
        safe, broken = 0.5, 5.0  # how far the tap is open, from safe to dangerous
        for _ in range(4):
            step = (broken - safe) / 9
            grid = [safe + step * k for k in range(9)] + [broken]
            swept = yield "chora_run_sweep", {"model_uri": "sketches/bathtub.json", "changes": limit,
                                              "sweep_spec": SPEC | {"seeds": {"first": 0, "count": 20}, "grid": {"opening": grid}}}
            assert swept["ok"] and not swept["approved"]
            broken = swept["finding"]["parameters"]["opening"]
            safe = max(v for v in grid if v < broken * (1 - 1e-5))  # an answer has six digits
            if (broken - safe) / broken < 0.01:
                break
        past = yield "chora_rewind_inspect", {"trace_uri": swept["inspect"], "target_tick": swept["finding"]["tick"]}
        assert past["ok"] and past["run_status"] == "BREACH"
        seen.update(safe=safe, broken=broken, swept=swept)
        return f"holds at {safe}, floods at {broken}; {swept['card']}"

    tools = run_mission(tmp_path, "sim-system", script)
    assert tools[0] == "chora_validate_model" and tools[-1] == "chora_rewind_inspect"
    print(seen["safe"], seen["broken"], seen["swept"]["card"])
    assert seen["safe"] < seen["broken"] < seen["safe"] * 1.01
    # 5 % of the water drains each second, so it settles at opening / 0.05 and reaches 35 at 1.75.
    assert seen["safe"] <= 1.75 <= seen["broken"]
    run = card(seen["swept"])["run"]
    assert run["tick"] == seen["swept"]["finding"]["tick"] and run["parameters"]["opening"] == pytest.approx(seen["broken"], rel=1e-5)


@pytest.mark.live
@requires_bwrap
@pytest.mark.skipif(not all(os.environ.get(name) for name in LIVE), reason=f"set {', '.join(LIVE)}")
def test_capacity_tune_refuses_what_would_run_out_of_memory(tmp_path):
    seen = {}

    def script():
        pool = "workers/metron_compact.json"
        assert (yield "chora_run_sweep", {"model_uri": pool})["approved"]
        crowded = yield "chora_run_sweep", {"model_uri": pool, "changes": {"workers": 2}}
        assert not crowded["approved"] and crowded["finding"]["where"] == "no OOM cascade"
        seen["roomy"] = yield "chora_run_sweep", {"model_uri": pool, "changes": {"workers": 2, "memory_limit_mb": 7000}}
        seen["crowded"] = crowded
        return "two workers need more memory"

    run_mission(tmp_path, "capacity-tune", script)
    assert seen["roomy"]["approved"]
    assert card(seen["crowded"])["kind"] == "workers"
