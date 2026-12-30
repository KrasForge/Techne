"""Claude Code and Antigravity as models: the harness runs the tools, the program only thinks."""

import asyncio
import json

import pytest
from praxis_harness.providers.base import ProviderError
from praxis_harness.providers.login import LEFT_OUT, RECORD_CHARS, LoginModel, transcript
from praxis_harness.providers.registry import ProviderConfig
from praxis_harness.tools import TOOL_SCHEMAS

from conftest import requires_bwrap
from test_driver import run_executor

USER = [{"role": "user", "content": "do it"}]
#: Stands for either program: calls the tools that PLAN names, and answers with what it has seen.
PROGRAM = '''#!/usr/bin/python3
import json, os, pathlib, subprocess, sys, time
home = pathlib.Path(os.environ["HOME"])
claude = "--strict-mcp-config" in sys.argv
task = sys.stdin.read() if claude else json.loads(sys.stdin.read())["message"]["content"]
config = json.loads((pathlib.Path(sys.argv[sys.argv.index("--mcp-config") + 1]) if claude else home / ".gemini/config/mcp_config.json").read_text())["mcpServers"]
(name, server), = config.items()
link = subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
def tell(**said): link.stdin.write(json.dumps({"jsonrpc": "2.0", **said}) + "\\n"); link.stdin.flush()
def ask(n, method, **params):
    tell(id=n, method=method, params=params)
    return json.loads(link.stdout.readline())["result"]
def step(n):
    if claude: print(json.dumps({"type": "assistant", "message": {"id": n, "usage": {"input_tokens": 10, "output_tokens": 1, "cache_read_input_tokens": 5}}}), flush=True)
    else: print(json.dumps({"event": "step_update", "step_update": {"step_index": n, "usage": {"input_tokens": 10, "output_tokens": 1, "cache_read_tokens": 5}}}), flush=True)
    time.sleep(.2)
ask(1, "initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "t", "version": "1"})
tell(method="notifications/initialized")
tools = [t["name"] for t in ask(2, "tools/list")["tools"]]
got = []
for n, (tool, arguments) in enumerate(PLAN if "has already begun" not in task else []):
    step(n)
    got.append(ask(3 + n, "tools/call", name=tool, arguments=arguments)["content"][0]["text"])
step(99)
said = json.dumps({"got": got, "tools": tools, "task": task, "argv": sys.argv[1:], "env": dict(os.environ), "hidden": [p for p in SECRETS if os.path.exists(p)],
    "settings": None if claude else json.loads((home / ".gemini/antigravity-cli/settings.json").read_text())})
total = {"input_tokens": 100, "output_tokens": 30, "cache_read_input_tokens": 7, "cache_read_tokens": 7}
print(json.dumps({"type": "result", "is_error": False, "result": said, "usage": total} if claude else
                 {"event": "result", "result": {"status": "SUCCESS", "response": said, "usage": total}}))
'''


def model(tmp_path, kind, plan=(), program=PROGRAM, name="default"):
    login = tmp_path / "login"
    login.mkdir(exist_ok=True)
    there = tmp_path / "program"
    there.write_text(program.replace("PLAN", repr(list(plan))).replace("SECRETS", repr([str(tmp_path / "ws"), str(login), str(there.parent / "key")])))
    there.chmod(0o755)
    (tmp_path / "key").write_text("secret")
    given = {"api_key": "sk-ant-oat01-secret"} if kind == "claude_code" else {"login": str(login)}
    return ProviderConfig("mine", kind, program=str(there), **given).build(name)


both = pytest.mark.parametrize("kind", ["claude_code", "antigravity"])


def result(turn, content):
    call = turn.tool_calls[0]
    return [{"role": "assistant", "content": "", "tool_calls": [{"call_id": call.call_id, "name": call.name, "arguments": call.arguments}]},
            {"role": "tool", "call_id": call.call_id, "name": call.name, "content": content}]


@both
def test_each_call_is_a_turn_of_the_harness_and_steering_gets_in(tmp_path, kind):
    async def go():
        one = model(tmp_path, kind, [("workspace_fs", {"op": "list"}), ("workspace_exec", {"argv": ["id"]})], name="some-model")
        first = await one.complete("SYS", TOOL_SCHEMAS, USER)
        messages = [*USER, *result(first, "a.txt")]
        second = await one.complete("SYS", TOOL_SCHEMAS, messages)
        messages += [*result(second, "uid=1"), {"role": "user", "content": "hurry"}]
        last = await one.complete("SYS", TOOL_SCHEMAS, messages)
        assert one.process is None and one.directory is None  # nothing is left
        return one, first, second, last
    one, first, second, last = asyncio.run(go())
    assert one.label == "mine/some-model"
    assert [(t.tool_calls[0].name, t.tool_calls[0].arguments) for t in (first, second)] == [
        ("workspace_fs", {"op": "list"}), ("workspace_exec", {"argv": ["id"]})]
    seen = json.loads(last.text)
    assert last.tool_calls == () and seen["got"][0] == "a.txt" and seen["got"][1].startswith("uid=1") and "hurry" in seen["got"][1]
    assert sorted(seen["tools"]) == sorted(t["name"] for t in TOOL_SCHEMAS)
    assert first.usage["input_tokens"] == 10
    assert {k: sum(t.usage[k] for t in (first, second, last)) for k in ("input_tokens", "output_tokens")} == {"input_tokens": 100, "output_tokens": 30}
    assert seen["hidden"] == [] and "sk-ant" not in " ".join(seen["argv"])
    assert seen["argv"][seen["argv"].index("--model") + 1] == "some-model"
    if kind == "claude_code":
        assert seen["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-secret"
        assert seen["argv"][seen["argv"].index("--tools") + 1] == "" and seen["argv"][seen["argv"].index("--setting-sources") + 1] == ""
    else:
        assert "mcp(harness/workspace_exec)" in seen["settings"]["permissions"]["allow"]
        assert {"command(*)", "read_file(*)", "write_file(*)", "read_url(*)"} <= set(seen["settings"]["permissions"]["deny"])


@both
def test_a_resumed_run_starts_with_its_record(tmp_path, kind):
    async def go():
        one = model(tmp_path, kind, [("workspace_fs", {})])
        first = await one.complete("SYS", TOOL_SCHEMAS, USER)
        await one.aclose()
        messages = [*USER, *result(first, "the listing")]
        again = model(tmp_path, kind)
        again.prime("SYS", TOOL_SCHEMAS, messages)
        return await again.complete("SYS", TOOL_SCHEMAS, messages)
    task = json.loads(asyncio.run(go()).text)["task"]
    assert "do it" in task and "the listing" in task and "workspace_fs" in task
    assert transcript(USER) == "do it"


def test_a_cancelled_turn_stops_the_program(tmp_path):
    async def go():
        one = model(tmp_path, "claude_code", program="#!/usr/bin/python3\nimport time\ntime.sleep(60)\n")
        turn = asyncio.create_task(one.complete("SYS", TOOL_SCHEMAS, USER))
        while one.process is None:
            await asyncio.sleep(0.01)
        process = one.process
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
        return process.returncode
    assert asyncio.run(go()) == -9


def test_a_failure_says_why(tmp_path):
    said = 'print(json.dumps({"type": "result", "is_error": True, "result": "You have hit your session limit"}))'
    for program, why in ((f"import json\n{said}", "hit your session limit"), ("raise SystemExit(3)", "provider_program_ended:3")):
        with pytest.raises(ProviderError, match=why):
            asyncio.run(model(tmp_path, "claude_code", program=f"#!/usr/bin/python3\n{program}\n").complete("SYS", TOOL_SCHEMAS, USER))


def test_without_a_login_nothing_starts(tmp_path):
    with pytest.raises(ValueError, match="API key"):
        ProviderConfig("c", "claude_code")
    with pytest.raises(ValueError, match="login"):
        ProviderConfig("a", "antigravity")
    with pytest.raises(ValueError, match="login and program"):
        ProviderConfig("o", "openai_chat", program="/bin/sh")
    gone = LoginModel("antigravity", "default", login=str(tmp_path / "gone"), program="/usr/bin/true")
    with pytest.raises(ProviderError, match="not_signed_in"):
        asyncio.run(gone.complete("SYS", TOOL_SCHEMAS, USER))


@requires_bwrap
def test_the_harness_stops_the_program_when_its_limit_ends_the_run(tmp_path):
    one = model(tmp_path, "claude_code", [("workspace_fs", {"op": "list", "path": "."})] * 60)
    executor, outcome, _ = run_executor(tmp_path, one)
    assert outcome.reason == "harness_turn_limit" and one.process is None
    assert executor.cache_summary("a")["input_tokens"] >= 10


def test_the_record_for_a_new_program_leaves_out_the_oldest_results():
    past = [m for n in range(400) for m in (
        {"role": "assistant", "content": "", "tool_calls": [{"call_id": str(n), "name": "workspace_exec", "arguments": {"argv": [f"step-{n}"]}}]},
        {"role": "tool", "call_id": str(n), "name": "workspace_exec", "content": f"result-{n} " + "x" * 2000})]
    messages = [{"role": "user", "content": "do it"}, *past]
    before = json.dumps(messages)
    said = transcript(messages)
    assert len(said) < RECORD_CHARS + 1000 and json.dumps(messages) == before
    assert "result-0 " not in said and "step-0" in said and "result-399 " in said and said.count(LEFT_OUT) > 100
    assert LEFT_OUT not in transcript(messages[:21])
