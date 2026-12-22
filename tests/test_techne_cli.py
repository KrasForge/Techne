"""``techne run`` and its companions, as a person uses them."""

import asyncio
import json
import signal
import subprocess
import sys
import time
from pathlib import Path

from conftest import requires_bwrap
from prefix_cache_server import PrefixCacheServer

ROOT = Path(__file__).parents[1]
SUITE = Path(__file__).parent / "fixtures" / "suite_mcp.py"


def techne(*argv, cwd, state=True):
    return subprocess.Popen([sys.executable, "-m", "techne.cli", *map(str, argv), *(["--state", str(cwd / "state")] if state else [])],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=cwd)


def finished(process):
    out, err = process.communicate(timeout=40)
    return process.returncode, out, err


def config(tmp_path, url, extra=""):
    (tmp_path / "work").mkdir(exist_ok=True)
    (tmp_path / "worker.toml").write_text(f"""
default_model = "mock/m"
profiles_dir = "{ROOT / 'profiles'}"
[providers.mock]
kind = "openai_chat"
base_url = "{url}"
[prices."mock/m"]
input = 1000.0
{extra}""" + "".join(f"""
[mcp.{name}]
transport = "stdio"
command = ["{sys.executable}", "{SUITE}", "{name}", "{tmp_path / 'log'}"]
discovery = "live"
""" for name in ("laplace", "logos")))


def served(tmp_path, script, use, extra=""):
    async def go():
        async with PrefixCacheServer(script) as server:
            config(tmp_path, server.url, extra)
            return await asyncio.to_thread(use, server)
    return asyncio.run(go())


def invoke(server, tool):
    return ("tool", "invoke_capability", {"server": server, "tool": tool, "arguments": {}})


@requires_bwrap
def test_a_profile_run_moves_to_its_next_phase_on_resume(tmp_path):
    script = [invoke("laplace", "where"), invoke("logos", "run_z3_check"), ("text", "reproduced"),
              invoke("logos", "run_z3_check"), ("text", "proved")]

    def use(server):
        first = finished(techne("run", "why did it crash", "--config", "worker.toml", "--workspace", "work", "--id", "j",
                                "--profile", "root-cause-debugger", cwd=tmp_path))
        second = finished(techne("resume", "j", "--phase", "prove", cwd=tmp_path))
        return first, second, server.bodies
    first, second, bodies = served(tmp_path, script, use)
    assert first[:2] == (0, "reproduced\n") and second[:2] == (0, "proved\n"), (first, second)
    results = [json.loads(m["content"]) for m in bodies[-1]["messages"] if m["role"] == "tool"]
    assert results == [{"ok": "where"}, {"error": "capability_not_in_phase"}, {"ok": "run_z3_check"}]
    assert len({json.dumps([b["tools"], b["messages"][0]]) for b in bodies}) == 1  # one frozen head for both
    assert finished(techne("run", "again", "--config", "worker.toml", "--workspace", "work", "--id", "j", cwd=tmp_path))[0] == 2


@requires_bwrap
def test_a_ceiling_and_the_reports(tmp_path):
    step = ("tool", "workspace_exec", {"argv": ["true"]})

    def use(server):
        return (finished(techne("run", "loop", "--config", "worker.toml", "--workspace", "work", "--id", "j",
                                "--limit", "cost_usd=2.5", cwd=tmp_path)),
                finished(techne("cost", "--json", cwd=tmp_path)))
    run, cost = served(tmp_path, [step] * 50, use)
    assert run[0] == 3 and "harness_budget_exhausted (cost_usd)" in run[2] and "techne resume j" in run[2]
    row, = json.loads(cost[1])
    assert row["status"] == "harness_budget_exhausted" and row["budget"]["spent"]["cost_usd"] >= 2.5 and row["turns"] < 50
    code, out, _ = finished(techne("eval", "work/.praxis/telemetry", cwd=tmp_path, state=False))
    assert code == 0 and json.loads(out)["key"] == "mock/m"
    assert finished(techne("replay", "nobody", cwd=tmp_path))[0] == 2


@requires_bwrap
def test_ctrl_c_pauses_at_a_boundary(tmp_path):
    step = ("tool", "workspace_exec", {"argv": ["sh", "-c", "echo x >> out; sleep 0.3"]})

    def use(server):
        process = techne("run", "loop", "--config", "worker.toml", "--workspace", "work", "--id", "j", cwd=tmp_path)
        while not (tmp_path / "work" / "out").exists():
            assert process.poll() is None
            time.sleep(0.01)
        busy = finished(techne("resume", "j", cwd=tmp_path))
        process.send_signal(signal.SIGINT)
        paused = finished(process)
        done = (tmp_path / "work" / "out").read_text().count("x")
        server.script = [("text", "end")]
        return busy, paused, done, finished(techne("resume", "j", cwd=tmp_path))
    busy, paused, done, resumed = served(tmp_path, [step] * 50, use)
    assert busy[0] == 2 and "process_running" in busy[2]
    assert paused[0] == 3 and "harness_paused" in paused[2] and done >= 1
    assert resumed[:2] == (0, "end\n") and (tmp_path / "work" / "out").read_text().count("x") == done


def test_a_workspace_that_cannot_be_checkpointed_is_refused(tmp_path):
    config(tmp_path, "http://127.0.0.1:1")
    inside = techne("run", "x", "--config", "worker.toml", "--workspace", ".", cwd=tmp_path)
    assert finished(inside)[0] == 2  # the state directory would be inside
    (tmp_path / "work" / "link").symlink_to("/etc")
    code, _, err = finished(techne("run", "x", "--config", "worker.toml", "--workspace", "work", cwd=tmp_path))
    assert code == 2 and "workspace_symlink" in err and "Traceback" not in err


def test_check_and_skeleton(tmp_path):
    config(tmp_path, "http://127.0.0.1:1")
    assert finished(techne("check", "--config", "worker.toml", cwd=tmp_path, state=False))[:2] == (0, "ok\n")
    (tmp_path / "a.rs").write_text("fn f() -> u8 {\n    let first = 1;\n    first + 1\n}\n")
    assert finished(techne("skeleton", "a.rs", cwd=tmp_path, state=False))[1] == "fn f() -> u8 { /* 2 lines */ }\n"
