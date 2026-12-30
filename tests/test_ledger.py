"""TECHNE-208: the append-only ledger, hard ceilings, and a resume that repeats nothing."""

import asyncio
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from praxis.executors.outcomes import OutcomeStatus
from praxis.executors.protocol import ExecutionRequest
from praxis.kernel.spec import ProcessSpec
from praxis.storage.sqlite import SQLiteStore
from praxis.workspaces.local import LocalWorkspaces

from praxis_harness.checkpoint import CheckpointError, CheckpointStore
from praxis_harness.executor import AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.ledger import TurnLedger
from praxis_harness.limits import LimitError, Limits
from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall
from praxis_harness.routing import Price

from conftest import requires_bwrap
from prefix_cache_server import PrefixCacheServer

ROOT = Path(__file__).parents[1]
SESSION = Draft202012Validator(json.loads((ROOT / "schemas" / "techne.session-v2.json").read_text()))
USAGE = {"input_tokens": 100, "output_tokens": 10, "cache_read_input_tokens": 900, "cache_creation_input_tokens": 0}


class ThenFails(ScriptedModel):
    async def complete(self, system, tools, messages):
        if not self.turns:
            raise ConnectionError("provider down")
        return await super().complete(system, tools, messages)


def append(n, **more):
    """A side effect that shows when it happens twice."""
    return ModelTurn(tool_calls=(ToolCall(f"c{n}", "workspace_exec", {"argv": ["sh", "-c", f"echo {n} >> effects"]}),), **more)


def start(tmp_path, model, harness=None, *, handle=None, fence=None, wait=True, **options):
    workspaces = LocalWorkspaces(tmp_path / "ws")
    handle = handle or workspaces.create("p")
    store = SQLiteStore(tmp_path / "harness.db")
    executor = AgentExecutor(workspaces, fence or Fence(1), lambda request: model, checkpoints=CheckpointStore(store), **options)
    path = workspaces.path_for(handle, "p")
    request = ExecutionRequest("p", os.urandom(4).hex(), ProcessSpec("count", "harness", metadata={"harness": harness or {}}),
                               handle.workspace_id, path)

    async def go():
        control = await executor.start(request)
        return control, await executor.collect_result(request.attempt_id) if control.applied else None
    control, outcome = asyncio.run(go())
    return control, outcome, path, handle, TurnLedger(store)


def test_the_ledger_only_grows_and_an_edit_is_an_error(tmp_path):
    ledger = TurnLedger(SQLiteStore(tmp_path / "l.db"))
    for n in range(3):
        ledger.append("p", n, "progress", {"unproductive_turns": n})
    raw = sqlite3.connect(tmp_path / "l.db")
    for statement in ("UPDATE harness_ledger SET turn=9", "DELETE FROM harness_ledger"):
        with pytest.raises(sqlite3.DatabaseError, match="append_only"):
            raw.execute(statement)
    assert len(ledger.rows("p")) == 3
    raw.execute("DROP TRIGGER harness_ledger_no_update")  # someone with write access to the file
    raw.execute("UPDATE harness_ledger SET body='{\"unproductive_turns\":0}' WHERE seq=2")
    raw.commit()
    with pytest.raises(CheckpointError, match="ledger_chain"):
        ledger.rows("p")


@requires_bwrap
def test_the_session_document_is_valid_after_every_step(tmp_path):
    seen = []
    ledger = TurnLedger(SQLiteStore(tmp_path / "harness.db"))

    def check(process_id):
        document = ledger.session(process_id)
        SESSION.validate(document)
        seen.append(document["status"])
    model = ScriptedModel([append(1, usage=USAGE), ModelTurn(tool_calls=(
        ToolCall("big", "workspace_exec", {"argv": ["seq", "9999"]}),), usage=USAGE), ModelTurn(text="done", usage=USAGE)])
    start(tmp_path, model, {"model": "m/x"}, on_step=check, prices={"m/x": Price(input=1.0, output=10.0, cache_read=0.1)})
    document = ledger.session("p")
    assert seen[-1] == "harness_completed" and seen[0] == "running" and len(seen) >= 9
    assert len(document["artifacts"]) == 1 and [c["status"] for t in document["turns"] for c in t["tool_calls"]] == ["done"] * 2
    spent = document["budget"]["spent"]
    assert spent["input_tokens"] == 3000 and spent["output_tokens"] == 30 and spent["cost_usd"] == pytest.approx(0.00087)


@requires_bwrap
@pytest.mark.parametrize("limits,which,turns", [({"input_tokens": 3500}, "input_tokens", 3), ({"cost_usd": 0.0005}, "cost_usd", 2),
                                                ({"output_tokens": 20}, "output_tokens", 2),
                                                ({"unproductive_turns": 2}, "unproductive_turns", 3)])
def test_a_ceiling_stops_the_run_at_a_boundary_and_holds_over_a_resume(tmp_path, limits, which, turns):
    same = ModelTurn(tool_calls=(ToolCall("c", "workspace_exec", {"argv": ["true"]}),), usage=USAGE)
    harness = {"model": "m/x", "limits": limits}
    prices = {"m/x": Price(input=1.0, output=10.0, cache_read=0.1)}
    model = ScriptedModel([same] * 9)
    _, outcome, path, handle, ledger = start(tmp_path, model, harness, prices=prices)
    assert (outcome.status, outcome.reason, outcome.stderr) == (OutcomeStatus.PARTIAL, "harness_budget_exhausted", which)
    assert len(model.calls) == turns
    again = ScriptedModel([same])
    _, outcome, *_ = start(tmp_path, again, {**harness, "resume": True}, handle=handle, prices=prices)
    assert outcome.stderr == which and again.calls == []  # what was spent stays spent


@requires_bwrap
def test_the_wall_clock_cuts_into_a_running_command(tmp_path):
    model = ScriptedModel([ModelTurn(tool_calls=(ToolCall("c", "workspace_exec", {"argv": ["sleep", "30"]}),))])
    begin = time.monotonic()
    _, outcome, *_ = start(tmp_path, model, limits=Limits(wall_seconds=0.6))
    assert (outcome.reason, outcome.stderr) == ("harness_budget_exhausted", "wall_seconds") and time.monotonic() - begin < 3


def test_the_strictest_limit_wins():
    assert Limits(cost_usd=5, input_tokens=9).strictest(Limits(cost_usd=2, wall_seconds=1)) == Limits(9, 2, 1)
    for bad in ({"cost_usd": 0}, {"turns": 3}, {"input_tokens": 1.5}, {"wall_seconds": True}, {"cost_usd": float("nan")}, []):
        with pytest.raises(LimitError):
            Limits.parse(bad)


CONFIG = """
default_model = "mock/m"
[providers.mock]
kind = "openai_chat"
base_url = "{url}"
"""


def techne(tmp_path, *argv, **options):
    return subprocess.Popen([sys.executable, "-m", "techne.cli", *argv, "--state", str(tmp_path / "state")],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=tmp_path, **options)


class ByPosition(list):
    """The script, answered by how far the conversation is: a request sent again gets the same answer."""

    def __init__(self, script, server):
        super().__init__(script)
        self.server = server

    def pop(self, index=0):
        return self[sum(m["role"] == "tool" for m in self.server.bodies[-1]["messages"])]


def kill_and_resume(tmp_path, script, ready):
    """SIGKILL ``techne run`` once ``ready(effects)`` holds, then resume it in a new process."""
    workspace = tmp_path / "work"
    workspace.mkdir()

    async def go():
        async with PrefixCacheServer([]) as server:
            server.script = ByPosition(script, server)
            (tmp_path / "worker.toml").write_text(CONFIG.format(url=server.url))
            first = techne(tmp_path, "run", "count to twenty", "--config", "worker.toml", "--workspace", "work", "--id", "job")
            effects = workspace / "effects"
            deadline = time.monotonic() + 30
            while not (effects.exists() and ready(effects.read_text().split(), server)):
                assert first.poll() is None and time.monotonic() < deadline, first.stderr.read()
                await asyncio.sleep(0.002)
            first.send_signal(signal.SIGKILL)
            first.wait()
            before = len(server.bodies)
            second = techne(tmp_path, "resume", "job")
            out, err = await asyncio.to_thread(second.communicate, None, 40)
            assert second.returncode == 0, err
            return server.bodies, before, out, effects.read_text().split()
    return asyncio.run(go())


def step(n, tail=""):
    return ("tool", "workspace_exec", {"argv": ["sh", "-c", f"echo {n} >> effects{tail}"]})


@requires_bwrap
def test_a_run_killed_at_turn_14_of_20_continues_with_turn_15_and_repeats_nothing(tmp_path):
    script = [step(n) for n in range(1, 20)] + [("text", "counted")]
    # Turn 14's effect is there; the process dies somewhere between its result and turn 15.
    bodies, before, out, effects = kill_and_resume(tmp_path, script, lambda seen, server: len(seen) >= 14)
    assert out == "counted\n" and effects == [str(n) for n in range(1, 20)]  # every effect exactly once
    assert 14 <= before <= 16 and len(bodies) <= 21
    assert bodies[-1]["messages"][:len(bodies[12]["messages"])] == bodies[12]["messages"]  # the cached prefix survives
    rows = techne(tmp_path, "replay", "job").communicate()[0].splitlines()
    kinds = [json.loads(r)["kind"] for r in rows]
    assert kinds.count("start") == 2 and kinds[-1] == "outcome"
    session = json.loads(techne(tmp_path, "replay", "job", "--session").communicate()[0])
    SESSION.validate(session)
    assert session["attempts"] == 2 and [t["turn"] for t in session["turns"]] == list(range(1, 21))
    assert session == json.loads((tmp_path / "state" / "sessions" / "job.json").read_text())
    assert "harness_completed" in techne(tmp_path, "cost").communicate()[0]


@requires_bwrap
def test_a_command_that_was_running_at_the_kill_is_reported_and_not_repeated(tmp_path):
    script = [step(1), step(2, "; sleep 20"), ("tool", "workspace_fs", {"op": "read", "path": "effects"}), ("text", "handled")]
    bodies, _, out, effects = kill_and_resume(tmp_path, script, lambda seen, server: len(seen) == 2)
    assert out == "handled\n" and effects == ["1", "2"]
    told = [m for m in bodies[2]["messages"] if m["role"] == "tool"][-1]
    assert json.loads(told["content"])["error"] == "interrupted"


@requires_bwrap
def test_a_retry_from_scratch_owes_nothing_to_the_run_before_it(tmp_path):
    old = ThenFails([append(n, usage=USAGE) for n in range(1, 6)])  # five turns, then an error
    *_, ledger = start(tmp_path, old)
    pause = ThenFails([append(8, usage=USAGE)])                     # a new dispatch: one turn, then an error
    _, _, path, handle, _ = start(tmp_path, pause)
    assert ledger.spent("p").input_tokens == 1000 and ledger.tail("p", 1).assistant is None
    assert [t["turn"] for t in ledger.session("p")["turns"]] == [1] and len(ledger.rows("p")) > len(ledger.run("p"))
    model = ScriptedModel([ModelTurn(text="done")])
    _, outcome, *_ = start(tmp_path, model, {"resume": True}, handle=handle)
    assert outcome.stdout == "done" and (path / "effects").read_text() == "8\n"
    assert sum(m["role"] == "tool" for m in model.calls[0]) == 1


@requires_bwrap
def test_a_changed_workspace_does_not_resume(tmp_path):
    _, _, path, handle, _ = start(tmp_path, ThenFails([append(1), append(2)]))
    (path / "effects").write_text("edited\n")
    control, *_ = start(tmp_path, ScriptedModel([]), {"resume": True}, handle=handle)
    assert not control.applied and control.reason == "checkpoint_integrity_failed"


@requires_bwrap
def test_a_worker_crash_picks_up_the_workspace_it_left_behind(tmp_path):
    """The kernel dispatches the bundle from before the crash; the crashed attempt's directory has the real state."""
    class Dies(ScriptedModel):
        async def complete(self, system, tools, messages):
            if len(self.calls) == 2:
                os._exit(9)
            return await super().complete(system, tools, messages)
    child = os.fork()
    if child == 0:
        start(tmp_path, Dies([append(1), append(2)]))
        os._exit(0)
    assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 9
    model = ScriptedModel([append(3), ModelTurn(text="done")])
    control, outcome, path, *_ = start(tmp_path, model, {"resume": True})  # a fresh, empty workspace
    assert control.applied and outcome.stdout == "done" and (path / "effects").read_text().split() == ["1", "2", "3"]


@requires_bwrap
def test_a_run_cut_off_inside_a_tool_resumes_with_the_workspace_it_handed_back(tmp_path):
    """As over a kernel: the old directory is gone, a copy of it comes with the next dispatch."""
    import shutil

    cut = ModelTurn(tool_calls=(ToolCall("c", "workspace_exec", {"argv": ["sh", "-c", "echo 1 >> effects; sleep 30"]}),))
    _, outcome, path, handle, _ = start(tmp_path, ScriptedModel([cut]), {"limits": {"wall_seconds": 0.5}})
    assert outcome.stderr == "wall_seconds"
    workspaces = LocalWorkspaces(tmp_path / "ws")
    copies = [workspaces.create("p") for _ in range(2)]
    for copy in copies:
        shutil.copytree(path, workspaces.path_for(copy, "p"), dirs_exist_ok=True)
    shutil.rmtree(path)
    (workspaces.path_for(copies[0], "p") / "effects").write_text("edited")
    control, *_ = start(tmp_path, ScriptedModel([]), {"resume": True}, handle=copies[0])
    assert not control.applied and control.reason == "checkpoint_integrity_failed"
    model = ScriptedModel([ModelTurn(text="done")])
    _, outcome, *_ = start(tmp_path, model, {"resume": True}, handle=copies[1])
    assert outcome.stdout == "done" and json.loads(model.calls[0][-1]["content"])["error"] == "interrupted"


@requires_bwrap
def test_an_answered_run_goes_on_with_new_guidance(tmp_path):
    _, _, _, handle, _ = start(tmp_path, ScriptedModel([append(1), ModelTurn(text="first answer")]))
    model = ScriptedModel([])
    _, outcome, *_ = start(tmp_path, model, {"resume": True}, handle=handle)
    assert outcome.stdout == "first answer" and model.calls == []  # nothing to do: the same answer, no request
    CheckpointStore(SQLiteStore(tmp_path / "harness.db")).steer("p", "now in French")
    model = ScriptedModel([ModelTurn(text="réponse")])
    _, outcome, *_ = start(tmp_path, model, {"resume": True}, handle=handle)
    assert outcome.stdout == "réponse" and [m["role"] for m in model.calls[0][-2:]] == ["assistant", "user"]


@requires_bwrap
def test_a_turn_ended_by_the_output_limit_is_no_answer(tmp_path):
    cut = ModelTurn(text="so the crate has to", cut_off=True)
    model = ScriptedModel([append(1), ModelTurn(cut_off=True), append(2), cut, ModelTurn(text="done")])
    _, outcome, path, *_ = start(tmp_path / "a", model)
    assert outcome.status == OutcomeStatus.COMPLETED and outcome.stdout == "done"
    assert (path / "effects").read_text() == "1\n2\n"
    assert "output limit" in model.calls[2][-1]["content"] and model.calls[2][-2]["content"]
    # Twice in a row: the run stops without an answer. A resume goes on from there.
    _, outcome, _, handle, ledger = start(tmp_path / "b", ScriptedModel([append(1), cut, cut]))
    assert (outcome.status, outcome.reason) == (OutcomeStatus.PARTIAL, "harness_answer_cut_off")
    SESSION.validate(ledger.session("p"))
    model = ScriptedModel([ModelTurn(text="done")])
    _, outcome, *_ = start(tmp_path / "b", model, {"resume": True}, handle=handle)
    assert outcome.stdout == "done" and "output limit" in model.calls[0][-1]["content"]
