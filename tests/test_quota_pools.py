"""Subscription pools: the sabotage gates SAB-QUOTA-01 to 05, with stand-ins for the two programs."""

import asyncio
import hashlib
import json
import time
from pathlib import Path

import pytest

pytest.importorskip("praxis.quota")  # needs the Praxis release that has the governor

from praxis.executors.outcomes import OutcomeStatus
from praxis.executors.protocol import ExecutionRequest
from praxis.host.app import build_host
from praxis.host.auth import token_digest
from praxis.host.config import parse_host_config
from praxis.kernel.lifecycle import State
from praxis.kernel.process import ProcessSpec
from praxis.workspaces.local import LocalWorkspaces
from praxis_harness.cli import load_config
from praxis_harness.executor import AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.profiles import ProfileLibrary
from praxis_harness.providers.base import ProviderError, QuotaParked
from praxis_harness.quota import QuotaConfig, SubscriptionPools, check, google_host, used_up
from praxis_harness.routing import RoutingError
from praxis_harness.worker import HarnessWorker

from conftest import ASGITransport, requires_bwrap

SECRETS = ("ANTHROPIC_API_KEY", "CLAUDE_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS",
           "OPENAI_API_KEY")
CANARY = "sk-canary-4711"
USER = [{"role": "user", "content": "do it"}]
#: Either program. Its login directory says what is left (`left`), and how its turns end (`mode`); it notes each start there.
PROGRAM = '''#!/usr/bin/python3
import json, os, pathlib, subprocess, sys, time
home = pathlib.Path(os.environ["HOME"])
claude = "--strict-mcp-config" in sys.argv
usage = "/usage" in sys.argv or "usage" in sys.argv
if sys.argv[1:] == ["auth", "status"]: sys.exit((home / "signed-out").exists())
def note(**what):
    with open(home / "runs.jsonl", "a") as log: log.write(json.dumps(what) + "\\n")
note(usage=usage, argv=sys.argv[1:], environ=open("/proc/self/environ").read().split("\\0"), net=sorted(os.listdir("/sys/class/net")) if os.path.isdir("/sys/class/net") else open("/proc/net/dev").read().count(":"))
left = json.loads((home / "left").read_text())
now = time.time()
stamp = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
if usage and claude and (home / "signed-out").exists():
    print(json.dumps({"type": "result", "result": "Estimated cost: $0.0000"})); sys.exit()
if usage and claude:
    print(json.dumps({"type": "result", "result": f"Current session: {100 - left['claude']}% used · resets in 2h\\nCurrent week (all models): 10% used · resets in 3d"})); sys.exit()
if usage:
    until = left.get("until", now + 7200)
    full = until <= now
    print(json.dumps({"command": {"data": {"groups": [{"buckets": [
        {"id": f"{g}-{w}", "window": w, "remaining_fraction": 1 if full or w == "weekly" else left[g] / 100, "reset_time": stamp(until + 1 if w == "5h" else now + 9e4)}
        for w in ("5h", "weekly")]} for g in ("gemini", "3p")]}}})); sys.exit()
mode = (home / "mode").read_text() if (home / "mode").exists() else ""
task = sys.stdin.read() if claude else json.loads(sys.stdin.read())["message"]["content"]
if mode == "refuse" and left.get("until", now + 1) > now:
    if claude:
        print(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": now + 600}}))
        print(json.dumps({"type": "result", "is_error": True, "result": "Claude AI usage limit reached"})); sys.exit(1)
    sys.exit(3)
if mode == "login":
    print(json.dumps({"type": "result", "is_error": True, "result": "OAuth token revoked · Please run /login"} if claude else
                     {"event": "result", "result": {"status": "ERROR", "error": "Please sign in"}})); sys.exit(1)
if mode == "overage":
    print(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "isUsingOverage": True, "resetsAt": now + 600}}), flush=True)
    time.sleep(30)
config = json.loads((pathlib.Path(sys.argv[sys.argv.index("--mcp-config") + 1]) if claude else home / ".gemini/config/mcp_config.json").read_text())["mcpServers"]
(name, server), = config.items()
link = subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
def ask(n, method, **params):
    link.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params}) + "\\n"); link.stdin.flush()
    return json.loads(link.stdout.readline())["result"]
ask(1, "initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "t", "version": "1"})
if mode == "work" and "has already begun" not in task:
    ask(2, "tools/call", name="workspace_fs", arguments={"op": "write", "path": "half.txt", "content": "kept"})
    (home / "left").write_text(json.dumps({**left, "gemini": 5, "3p": 5})); (home / "mode").write_text("refuse")
    sys.exit(3)
said = "done"
total = {"input_tokens": 100, "output_tokens": 30, "cache_read_input_tokens": 7, "cache_read_tokens": 7}
print(json.dumps({"type": "result", "is_error": False, "result": said, "usage": total} if claude else
                 {"event": "result", "result": {"status": "SUCCESS", "response": said, "usage": total}}))
'''


class Bench:
    def __init__(self, tmp_path, *, claude=90, gemini=90, partner=90, local=None, margin=30, enclave='default_enclave = "internal_eng"'):
        self.path = tmp_path
        self.logins = {name: tmp_path / name for name in ("claude", "agy")}
        for login in self.logins.values():
            login.mkdir()
            (login / "left").write_text(json.dumps({"claude": claude, "gemini": gemini, "3p": partner}))
        program = tmp_path / "program"
        program.write_text(PROGRAM)
        program.chmod(0o755)
        self.policy = tmp_path / "router.toml"
        self.policy.write_text(f'''
[governor]
billing_mode = "subscription_only"
interactive_headroom_floor_pct = 20
soft_spillover_threshold_pct = 30
wake_margin_sec = {margin}
{enclave}
[pools.claude_max]
adapter = "claude_cli"
binary = "{program}"
cred_dir = "{self.logins["claude"]}"
models = {{ deep = "opus", fast = "sonnet" }}
[pools.ultra_gemini]
adapter = "agy_cli"
binary = "{program}"
cred_dir = "{self.logins["agy"]}"
usage_group_key = "gemini"
models = {{ deep = "gemini-deep", fast = "gemini-fast" }}
[pools.ultra_partner]
adapter = "agy_cli"
binary = "{program}"
cred_dir = "{self.logins["agy"]}"
usage_group_key = "3p"
models = {{ deep = "partner-deep", fast = "partner-fast" }}
[pools.local_llama]
adapter = "local_openai_socket"
unix_socket = "{tmp_path / "llama.sock"}"
requires_heavy_flock = true
allowed_enclaves = ["personal_vault", "internal_eng", "engagement_airgap", "pdk_nda_airgap"]
[waterfalls]
swe_plan_spec = ["claude_max:deep", "ultra_gemini:deep", "ultra_partner:deep"]
gemini_only = ["ultra_gemini:fast", "ultra_partner:fast"]
agy_first = ["ultra_gemini:fast", "ultra_partner:fast", "claude_max:fast"]
red_airgap_any = ["local_llama:local"]
''')
        self.pools = SubscriptionPools(QuotaConfig(self.policy, heavy_lock=tmp_path / "heavy.flock"), tmp_path / "data", local_ready=local)

    def mode(self, name, mode):
        (self.logins[name] / "mode").write_text(mode)

    def runs(self, name, usage=None):
        log = self.logins[name] / "runs.jsonl"
        said = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [run for run in said if usage is None or run["usage"] is usage]

    def model(self, authority='[{"resource": "executor", "actions": ["execute"], "scope": "*"}]', host=None, **harness):
        metadata = {"harness": {"task_class": "swe_plan_spec", **harness}, **({"praxis.quota": host} if host else {})}
        request = ExecutionRequest("p", "a", ProcessSpec("x", "harness", metadata=metadata), "w", self.path, authority_json=authority)
        return self.pools.model_for(request, lambda request: "ungoverned")


def one_turn(model):
    async def go():
        try:
            return await model.complete("SYS", [], USER)
        finally:
            await model.aclose()
    return asyncio.run(go())


@pytest.mark.parametrize("enclave", ["personal_vault", "engagement_airgap", "pdk_nda_airgap", "nobody_knows"])
def test_sab_01_a_red_enclave_never_starts_a_cloud_program(tmp_path, enclave):
    bench = Bench(tmp_path)
    for wish in ({"pool": "claude_max"}, {"pool": "ultra_gemini"}, {"model": "ant/claude"}):
        with pytest.raises(RoutingError, match="CUSTODY_EGRESS_DENIED"):
            bench.model(enclave=enclave, **wish)
    network = '[{"resource": "network", "actions": ["connect"], "scope": "example.org"}]'
    with pytest.raises(RoutingError, match="CUSTODY_EGRESS_DENIED"):
        bench.model(authority=network, enclave=enclave)
    if enclave != "nobody_knows":  # allowed on the local model, and that one is not there
        for host in (None, {"resume": True, "override": "floor"}):
            with pytest.raises(ProviderError, match="local_pool_unavailable"):
                one_turn(bench.model(enclave=enclave, host=host))
    else:
        with pytest.raises(RoutingError, match="CUSTODY_EGRESS_DENIED"):
            bench.model(enclave=enclave)
    assert bench.runs("claude") == bench.runs("agy") == []  # not even to ask what is left


def test_a_restricted_custody_class_is_as_red_as_its_enclave(tmp_path):
    bench = Bench(tmp_path)
    for enclave in ({}, {"enclave": "internal_eng"}):
        with pytest.raises(RoutingError, match="CUSTODY_EGRESS_DENIED"):
            bench.model(custody_class="pdk_nda_airgap", pool="claude_max", **enclave)
    with pytest.raises(RoutingError, match="CUSTODY_EGRESS_DENIED"):
        bench.model(custody_class="owner_private")


def test_work_without_an_enclave_gets_no_cloud_unless_the_policy_says_so(tmp_path):
    bench = Bench(tmp_path, enclave="")
    with pytest.raises(RoutingError, match="CUSTODY_EGRESS_DENIED"):
        bench.model()
    assert bench.model(task_class="other") == "ungoverned"


@requires_bwrap
@pytest.mark.parametrize("pool, login", [("claude_max", "claude"), ("ultra_gemini", "agy")])
def test_sab_02_no_api_key_reaches_a_program(tmp_path, monkeypatch, pool, login):
    for name in SECRETS:
        monkeypatch.setenv(name, CANARY)
    bench = Bench(tmp_path)
    assert one_turn(bench.model(pool=pool)).text == "done"
    assert len(bench.runs(login, usage=True)) == 1 and len(bench.runs(login, usage=False)) == 1
    for run in bench.runs(login):
        assert not [entry for entry in run["environ"] if CANARY in entry or entry.split("=")[0] in SECRETS]
        assert run["net"] in (1, ["lo"])  # its only way out is the proxy


@requires_bwrap
def test_sab_03_the_floor_of_claude_moves_deep_work_to_gemini(tmp_path):
    bench = Bench(tmp_path, claude=19, gemini=84)
    model = bench.model()
    assert one_turn(model).text == "done"
    served = model.quota_attributes
    assert (served["aristoteles.quota.pool_id"], served["aristoteles.quota.model_id"]) == ("ultra_gemini", "gemini-deep")
    assert served["aristoteles.quota.spillover_triggered"] is True and served["aristoteles.quota.remaining_5h_pct"] == 84
    assert bench.runs("claude", usage=False) == []


@requires_bwrap
def test_the_operator_may_spend_the_reserve(tmp_path):
    model = Bench(tmp_path, claude=19).model(host={"resume": True, "override": "floor"}, pool="claude_max")
    assert one_turn(model).text == "done"


@requires_bwrap
@pytest.mark.parametrize("mode", ["refuse", "overage"])
def test_a_limit_met_in_a_turn_moves_the_same_turn_elsewhere(tmp_path, mode):
    bench = Bench(tmp_path)
    bench.mode("claude", mode)
    model, begun = bench.model(), time.monotonic()
    assert one_turn(model).text == "done"
    assert model.quota_attributes["aristoteles.quota.pool_id"] == "ultra_gemini" and time.monotonic() - begun < 20
    assert bench.pools.governor.ledger.exhausted_until("claude_max") == pytest.approx(time.time() + 600, abs=30)
    assert bench.pools.changed.is_set()


@requires_bwrap
def test_a_pool_that_nobody_is_signed_in_to_is_passed_over(tmp_path):
    bench = Bench(tmp_path)
    (bench.logins["claude"] / "signed-out").touch()
    model = bench.model()
    assert one_turn(model).text == "done" and model.quota_attributes["aristoteles.quota.pool_id"] == "ultra_gemini"
    assert bench.runs("claude", usage=False) == []  # it answers /usage without a login too, which must not look like room
    states = {p["id"]: p["state"] for p in asyncio.run(bench.pools.governor.status())["pools"]}
    assert states["claude_max"] == "unknown" and states["ultra_gemini"] == "ready"


@requires_bwrap
@pytest.mark.parametrize("name, task_class, served", [("claude", "swe_plan_spec", "ultra_gemini"), ("agy", "agy_first", "claude_max")])
def test_a_login_that_ends_in_a_turn_moves_the_turn_elsewhere(tmp_path, name, task_class, served):
    bench = Bench(tmp_path)
    bench.mode(name, "login")
    model = bench.model(task_class=task_class)
    assert one_turn(model).text == "done" and model.quota_attributes["aristoteles.quota.pool_id"] == served
    assert len(bench.runs(name, usage=False)) == 1  # the other pool of the same login is not tried
    bench.pools.signed_out.clear()  # as after ten minutes
    for pool in bench.pools.governor.policy.pools:
        bench.pools.governor.forget(pool)
    (bench.logins[name] / "mode").unlink()
    assert one_turn(bench.model(task_class=task_class)).text == "done" and len(bench.runs(name, usage=False)) == 2


@requires_bwrap
def test_when_every_pool_refuses_the_run_is_parked(tmp_path):
    bench = Bench(tmp_path)
    bench.mode("agy", "refuse")
    with pytest.raises(QuotaParked) as parked:
        one_turn(bench.model(task_class="gemini_only"))
    assert parked.value.window == "5h" and parked.value.wake_at > time.time() + 30


def test_only_a_limit_counts_as_one():
    class Agy:
        adapter = "agy_cli"

    class Claude:
        adapter = "claude_cli"
    assert used_up(Agy, ProviderError("provider_program_ended:3")) and not used_up(Claude, ProviderError("provider_program_ended:3"))
    assert not used_up(Agy, ProviderError("provider_program_ended:1"))


def test_a_model_of_ones_own_and_a_missing_grant(tmp_path):
    bench = Bench(tmp_path)
    assert bench.model(model="ant/claude") == "ungoverned" and bench.model(task_class="other") == "ungoverned"
    assert bench.model(authority="[]").granted is None  # the policy file decides
    other = '[{"resource": "executor", "actions": ["execute"], "scope": "provider:ant"}]'
    with pytest.raises(RoutingError, match="provider_not_granted"):
        bench.model(authority=other)
    only = '[{"resource": "executor", "actions": ["execute"], "scope": "provider:ultra_partner"}]'
    assert bench.model(authority=only).granted == {"ultra_partner"}


@requires_bwrap
@pytest.mark.parametrize("pool, login", [("claude_max", "claude"), ("ultra_gemini", "agy")])
def test_sab_05_the_programs_have_no_tools_of_their_own(tmp_path, pool, login):
    bench = Bench(tmp_path)
    one_turn(bench.model(pool=pool))
    (run,) = bench.runs(login, usage=False)
    argv = run["argv"]
    if login == "claude":
        assert argv[argv.index("--tools") + 1] == "" and "--strict-mcp-config" in argv
        assert all(name.startswith("mcp__harness__") for name in argv[argv.index("--allowedTools") + 1].split(",") if name)
    else:  # an agent of ours without tools: a deny rule does not stop Antigravity's subagents
        assert argv[argv.index("--agent") + 1] == "harness"


def test_the_hosts_are_the_vendors():
    assert google_host("oauth2.googleapis.com") and google_host("daily-cloudcode-pa.googleapis.com")
    assert not google_host("evil-cloudcode-pa.googleapis.com") and not google_host("storage.googleapis.com")


def test_the_configuration(tmp_path):
    bench = Bench(tmp_path)
    file = tmp_path / "worker.toml"
    head = ('worker_id = "w"\ndata_dir = "d"\nregistry_url = "http://127.0.0.1:1"\n'
            'registry_token_env = "R"\nkernel_token_env = "K"\n')
    env = {"R": "r", "K": "k", "C": "claude-token"}
    file.write_text(head + f'[quota]\npolicy = "{bench.policy}"\nclaude_token_env = "C"\n')
    config = load_config(file, env)
    assert config.quota.claude_token == "claude-token" and "claude-token" not in config.scrubber().text("x claude-token y")
    assert check(config.quota) == []
    bench.logins["agy"].rename(tmp_path / "gone")
    assert check(config.quota) == []  # the other login is enough to work with
    bench.logins["claude"].rename(tmp_path / "gone too")
    assert len(check(QuotaConfig(bench.policy))) == 3
    assert check(config.quota, {"claude_max"}) == ["quota pool claude_max has the name of a provider"]
    file.write_text(head + "[quota]\n")
    with pytest.raises(ValueError, match="quota supports only"):
        load_config(file, env)
    with pytest.raises(ValueError, match="no waterfall"):
        SubscriptionPools(QuotaConfig(bench.policy, "nothing"), tmp_path / "other")


@requires_bwrap
def test_sab_04_a_run_parks_with_its_checkpoint_and_finishes_after_the_reset(tmp_path):
    """The whole way: host, worker, harness and program. The window that runs dry is reset 15 seconds later."""
    bench = Bench(tmp_path, margin=1)
    bench.mode("agy", "work")
    (bench.logins["agy"] / "left").write_text(json.dumps({"gemini": 90, "3p": 15, "until": time.time() + 15}))
    client, registration, dispatch = "m" * 40, "r" * 48, "d" * 48
    config = parse_host_config({
        "data_dir": str(tmp_path / "host"), "executors": ["fake"],
        "clients": [{"id": "modulo", "token_sha256": token_digest(client), "roles": ["submit", "read", "control"]}],
        "remote": {"executors": ["harness"], "dispatch_token_env": "DISPATCH",
                   "workers": [{"id": "worker-1", "url": "http://127.0.0.1:9443",
                                "token_sha256": hashlib.sha256(registration.encode()).hexdigest()}]}})

    class Lazy:
        node = None

        async def request(self, *args):
            return await self.node.request(*args)

    async def go():
        lazy = Lazy()
        host = build_host(config, environ={"DISPATCH": dispatch}, remote_transports={"worker-1": lazy})
        worker = HarnessWorker("worker-1", tmp_path / "worker", ASGITransport(host.app, registration), dispatch,
                               bench.pools.governed(lambda request: None), heartbeat_seconds=0.05, quota=bench.pools)
        await worker.register()
        lazy.node = ASGITransport(worker.app(), dispatch)
        await worker.heartbeat()
        worker.start_heartbeats()
        me = ASGITransport(host.app, client)
        try:
            sent = await me.request("POST", "/v1/processes", {
                "objective": "write half.txt", "executor": "harness", "contract": {"required_outputs": ["half.txt"]},
                "metadata": {"harness": {"task_class": "gemini_only"}}})
            pid, begun = sent["process_id"], time.time()
            async with asyncio.timeout(14):
                while pid not in host.kernel.parked:
                    assert host.kernel.processes[pid].state is not State.FAILED, host.kernel.result(pid).outcome
                    await asyncio.sleep(0.05)
            assert host.kernel.processes[pid].state is State.SUSPENDED
            assert list((tmp_path / "host" / "quota").glob("*.json"))
            seen = await me.request("GET", "/v1/quota", {})
            assert [entry["process_id"] for entry in seen["parked"]] == [pid]
            assert begun + 12 < seen["parked"][0]["parked_until_epoch_sec"] < begun + 40
            async with asyncio.timeout(10):
                while not seen["available"]:
                    await asyncio.sleep(0.1)
                    seen = await me.request("GET", "/v1/quota", {})
            assert {pool["id"] for pool in seen["pools"]} == {"claude_max", "ultra_gemini", "ultra_partner", "local_llama"}
            before = len(bench.runs("agy", usage=False))
            outcome = await asyncio.wait_for(asyncio.shield(host.remote.tasks[pid]), 45)
            assert outcome.status is OutcomeStatus.COMPLETED, outcome
            assert time.time() > begun + 14 and before == 1 and len(bench.runs("agy", usage=False)) == 2
            process = host.kernel.processes[pid]
            assert process.state is State.COMPLETED and process.counted_attempts == 1
        finally:
            for task in host.remote.tasks.values():
                task.cancel()
            await asyncio.gather(*host.remote.tasks.values(), return_exceptions=True)
            await worker.stop()
            host.close()
    asyncio.run(go())


def test_a_class_that_nothing_serves_gets_the_default_one(tmp_path):
    bench = Bench(tmp_path)
    request = ExecutionRequest("p", "a", ProcessSpec("x", "harness", metadata={"harness": {"task_class": "other"}}), "w", tmp_path)
    assert bench.pools.model_for(request, lambda request: None) is None
    pools = SubscriptionPools(QuotaConfig(bench.policy, "gemini_only"), tmp_path / "more")
    assert pools.model_for(request, lambda request: None).task_class == "gemini_only"
    assert pools.model_for(request, lambda request: "ungoverned") == "ungoverned"


def test_a_worker_without_pools_refuses_a_red_enclave(tmp_path):
    from praxis_harness.providers.registry import model_factory
    choose = model_factory({}, None)
    for enclave in ("pdk_nda_airgap", "nobody_knows"):
        with pytest.raises(RoutingError, match="CUSTODY_EGRESS_DENIED"):
            choose(ExecutionRequest("p", "a", ProcessSpec("x", "harness", metadata={"harness": {"enclave": enclave}}), "w", tmp_path))


@requires_bwrap
def test_a_shipped_playbook_starts_on_a_subscription_without_prices(tmp_path):
    bench = Bench(tmp_path)
    profiles = ProfileLibrary.load(Path(__file__).parent.parent / "profiles")
    for profile in profiles.profiles.values():
        assert all(limits.cost_usd is None for limits in (profile.limits, *(d.limits for d in profile.depths.values()))), profile.name
    workspaces = LocalWorkspaces(tmp_path / "ws")
    handle = workspaces.create("p")
    spec = ProcessSpec("work", "harness", inputs={"goal": "add f", "verify": "true"}, metadata={"harness": {
        "profile": "implementer", "depth": "recon", "task_class": "swe_plan_spec", "enclave": "internal_eng"}})
    request = ExecutionRequest("p", "a", spec, handle.workspace_id, workspaces.path_for(handle, "p"))

    async def go():
        executor = AgentExecutor(workspaces, Fence(1), bench.pools.governed(lambda request: None), profiles=profiles, unreviewed=True)
        control = await executor.start(request)
        return control, await executor.collect_result("a") if control.applied else None
    control, outcome = asyncio.run(go())
    assert control.applied, control
    assert bench.runs("claude", usage=False), outcome  # its answer is no result of the playbook, but it ran
