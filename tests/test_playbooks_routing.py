"""HARNESS-06: versioned playbook loader and model-routing telemetry."""

import asyncio
import hashlib
import json
from pathlib import Path

import httpx
import pytest
from praxis.executors.outcomes import OutcomeStatus
from praxis.executors.protocol import ExecutionRequest
from praxis.kernel.authority import Authority
from praxis.kernel.capabilities import Resource
from praxis.kernel.contracts import Contract
from praxis.kernel.runtime import Kernel
from praxis.kernel.spec import ProcessSpec
from praxis.remote.asgi import WorkerApplication
from praxis.remote.delegation import ChildDelegation
from praxis.remote.heartbeat import Heartbeats, RegistryRPC
from praxis.remote.placement import DistributedScheduler, WorkerPlacement, WorkerPlacementPolicy
from praxis.remote.workers import WorkerRegistry
from praxis.storage.sqlite import SQLiteStore
from praxis.workspaces.local import LocalWorkspaces

from praxis_harness.cli import check, load_config
from praxis_harness.executor import AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall
from praxis_harness.playbooks import PlaybookEntry, PlaybookError, PlaybookLibrary
from praxis_harness.prefix import canonical
from praxis_harness.providers.openai_chat import OpenAIChatModel
from praxis_harness.providers.registry import ProviderConfig, model_factory
from praxis_harness.routing import Price, Route, RouteTable, RoutingError
from praxis_harness.telemetry import TELEMETRY_DIR, TurnTelemetry, evaluation, from_usage_events, parse_usage_id, replay
from praxis_harness.worker import HarnessWorker

from conftest import ASGITransport, requires_bwrap
from prefix_cache_server import PrefixCacheServer

FIXTURES = Path(__file__).parent / "fixtures"
RESEARCH = "Research pattern: triangulate every claim across two independent sources before citing.\n"
DRAFTING = "Drafting standard: lead with the finding, then the evidence, then caveats.\n"


def library(tmp_path):
    entries = []
    for name, text in (("research-patterns", RESEARCH), ("drafting-standards", DRAFTING)):
        path = tmp_path / f"{name}.md"
        path.write_text(text)
        entries.append(PlaybookEntry(name, path, hashlib.sha256(text.encode()).hexdigest(), "2"))
    return PlaybookLibrary.load(entries), entries


def ref(text):
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def local_executor(tmp_path, model_for, playbooks=None, prices=None, name="ws", process="p"):
    workspaces = LocalWorkspaces(tmp_path / name)
    handle = workspaces.create(process)
    path = workspaces.path_for(handle, process)
    executor = AgentExecutor(workspaces, Fence(1), model_for, playbooks=playbooks, prices=prices)
    return executor, handle, path


def spec_request(handle, path, metadata, attempt="a", process="p", parent=None, grants=None):
    return ExecutionRequest(process, attempt, ProcessSpec("research the topic", "harness", metadata={"harness": metadata}),
                            handle.workspace_id, path, parent_id=parent,
                            authority_json=json.dumps(grants) if grants is not None else None)


@requires_bwrap
def test_a_loaded_playbook_keeps_prefix_sha256_identical_on_every_turn(tmp_path):
    playbooks, _ = library(tmp_path)
    script = [("tool", "workspace_fs", {"op": "write", "path": f"n{i}.txt", "content": str(i)}) for i in range(3)]

    class Recording(OpenAIChatModel):
        prefixes: list = []

        async def send(self, head, messages):
            self.prefixes.append(self.guard.prefix_sha256)
            return await super().send(head, messages)

    async def go():
        async with PrefixCacheServer(script + [("text", "done")]) as server:
            model = Recording("local-model", None, base_url=server.url)
            executor, handle, path = local_executor(tmp_path, lambda request: model, playbooks)
            request = spec_request(handle, path, {"playbooks": [ref(RESEARCH), ref(DRAFTING)]})
            assert (await executor.start(request)).applied
            executor.attach_playbook("p", ref(DRAFTING))       # mid-run: an immutable tail attachment
            return await executor.collect_result("a"), server.bodies, model.prefixes
    outcome, bodies, prefixes = asyncio.run(go())
    assert outcome.status == OutcomeStatus.COMPLETED and len(bodies) == 4
    assert len(set(prefixes)) == 1 and len(prefixes[0]) == 64             # identical prefix_sha256 every turn
    heads = {canonical([b["tools"], b["messages"][0]]) for b in bodies}
    assert len(heads) == 1                                                  # system + tools byte-identical
    system = bodies[0]["messages"][0]["content"]
    assert system.index(RESEARCH) < system.index(DRAFTING) and ref(RESEARCH) in system
    attachment = json.loads(bodies[0]["messages"][2]["content"])
    assert attachment["playbook"]["sha256"] == ref(DRAFTING)[7:] and attachment["playbook"]["text"] == DRAFTING
    for before, after in zip(bodies, bodies[1:]):
        assert after["messages"][:len(before["messages"])] == before["messages"]


def test_unknown_unpinned_or_tampered_playbooks_fail_closed_before_turn_1(tmp_path):
    playbooks, entries = library(tmp_path)
    model = ScriptedModel([ModelTurn(text="never")])
    executor, handle, path = local_executor(tmp_path, lambda request: model, playbooks)
    for refs in (["sha256:" + "0" * 64], [hashlib.sha256(RESEARCH.encode()).hexdigest()], "sha256:x",
                 [ref(RESEARCH), ref(RESEARCH)]):
        control = asyncio.run(executor.start(spec_request(handle, path, {"playbooks": refs}, attempt=str(refs))))
        assert (control.applied, control.reason) == (False, "playbook_not_verified")
    assert model.calls == []

    entries[0].path.write_text(RESEARCH + "edited after pinning\n")
    with pytest.raises(PlaybookError) as caught:
        PlaybookLibrary.load(entries)
    assert caught.value.code == "playbook_not_verified" and entries[0].sha256 in caught.value.detail

    config = tmp_path / "worker.toml"
    config.write_text(f'''worker_id = "w"\ndata_dir = "{tmp_path}"\nregistry_url = "http://r"\n
registry_token_env = "R"\nkernel_token_env = "K"\n
[playbooks.research-patterns]\npath = "{entries[0].path}"\nsha256 = "{entries[0].sha256}"\n''')
    problems = check(load_config(config, {"R": "r", "K": "k"}))
    assert any("playbook_not_verified" in p for p in problems)


def grant(scope):
    return {"resource": "executor", "actions": ["execute"], "scope": scope}


def test_routing_never_selects_an_ungranted_provider(tmp_path):
    table = RouteTable({"research": Route(("premium/big", "budget/small"), ("budget/tiny",))})
    providers = {"premium", "budget"}

    def request(grants, parent=None, metadata=None):
        return ExecutionRequest("p", "a", ProcessSpec("x", "harness", metadata={"harness": metadata or {
            "task_class": "research"}}), "w", tmp_path, parent_id=parent, authority_json=json.dumps(grants))
    assert table.select(request([grant("provider:premium"), grant("provider:budget")]), providers) == "premium/big"
    assert table.select(request([grant("provider:budget")]), providers) == "budget/small"
    assert table.select(request([grant("*")], parent="parent"), providers) == "budget/tiny"
    for grants in ([], [grant("provider:openai")], [grant("mcp:noesis")]):
        with pytest.raises(RoutingError) as caught:
            table.select(request(grants), providers)
        assert caught.value.code == "provider_not_granted"
    assert not table.applies(request([], metadata={"task_class": "research", "model": "premium/big"}))

    configs = {"premium": ProviderConfig("premium", "openai_chat", base_url="http://127.0.0.1:1/v1"),
               "budget": ProviderConfig("budget", "openai_chat", base_url="http://127.0.0.1:1/v1")}
    model_for = model_factory(configs, "premium/big", table)
    built = model_for(request([grant("provider:budget")]))
    assert isinstance(built, OpenAIChatModel) and built.label == "budget/small" and built.model == "small"
    with pytest.raises(RoutingError):
        model_for(request([]))

    executor, handle, path = local_executor(tmp_path, model_for)
    control = asyncio.run(executor.start(spec_request(handle, path, {"task_class": "research"}, grants=[])))
    assert (control.applied, control.reason) == (False, "provider_not_granted")


@requires_bwrap
def test_a_delegated_subagent_steps_down_to_a_cheaper_model_within_its_budget_fraction(tmp_path):
    table = RouteTable({"research": Route(("premium/big",), ("budget/small",))})
    chosen = {}

    def model_for(request):
        label = table.select(request, {"premium", "budget"})
        chosen["child" if request.parent_id else "parent"] = label
        if request.parent_id is None:
            model = ScriptedModel([ModelTurn(tool_calls=(ToolCall("1", "delegate_subprocess", {
                "objective": "skim the papers", "capabilities": ["executor:execute:provider:budget"],
                "budget_fraction": 0.25}),), usage={"input_tokens": 1000, "output_tokens": 100}),
                ModelTurn(text="parent done", usage={"input_tokens": 1000, "output_tokens": 100})])
        else:
            model = ScriptedModel([ModelTurn(text="3 relevant papers", usage={"input_tokens": 400, "output_tokens": 50})])
        model.label = label
        return model

    store = SQLiteStore(tmp_path / "kernel.db")
    registry = WorkerRegistry(store, lambda credential, worker_id: "operator" if credential == "Bearer reg" else None)
    heartbeats = Heartbeats(registry, ttl_seconds=60)
    prices = {"premium/big": Price(input=15.0, output=75.0), "budget/small": Price(input=0.25, output=1.25)}
    worker = HarnessWorker("harness-1", tmp_path / "worker", ASGITransport(WorkerApplication(RegistryRPC(heartbeats)), "reg"),
                           "kernel", model_for, capacity=2, heartbeat_seconds=0.05, lease_seconds=5, prices=prices)
    kernel = Kernel(store, LocalWorkspaces(tmp_path / "controller"), {},
                    authority=Authority(execution_defaults=frozenset({"harness"})))
    policy = WorkerPlacementPolicy("harness", required_features=frozenset({"cancel"}))

    async def go():
        await worker.register()
        assert await worker.heartbeat()
        scheduler = DistributedScheduler(kernel, WorkerPlacement(heartbeats), lambda w: ASGITransport(worker.app(), "kernel"))
        scheduler.request_handler = ChildDelegation(scheduler, lambda child_id: policy).handle
        parent = kernel.create(ProcessSpec("parent", "harness", budget={"tokens": 100_000, "cost_microusd": 1_000_000},
                                           metadata={"harness": {"task_class": "research"}}))
        for scope in ("provider:premium", "provider:budget"):
            kernel.authority.issue(parent.process_id, Resource.EXECUTOR, frozenset({"execute"}), scope)
        return parent, await scheduler.run(parent.process_id, policy)
    parent, outcome = asyncio.run(go())
    assert outcome.status == OutcomeStatus.COMPLETED
    assert chosen == {"parent": "premium/big", "child": "budget/small"}
    child = next(p for p in kernel.processes.values() if p.parent_id == parent.process_id)
    spent = {"tokens": 1100, "cost_microusd": 1000 * 15 + 100 * 75}                   # the parent's turn 1
    assert child.spec.budget == {"tokens": (100_000 - spent["tokens"]) // 4,          # 25% of what remains
                                 "cost_microusd": (1_000_000 - spent["cost_microusd"]) // 4}
    assert [c.scope for c in kernel.authority.view(child.process_id) if c.resource == Resource.EXECUTOR
            and c.scope.startswith("provider:")] == ["provider:budget"]
    child_usage = kernel.usage.total(child.process_id)
    assert child_usage["cost_microusd"] == round((400 * 0.25 + 50 * 1.25))           # 162.5 µ$ -> 162
    assert kernel.usage.total(parent.process_id)["cost_microusd"] == 2 * (1000 * 15 + 100 * 75)
    usage_ids = [e.usage_id for e in kernel.usage.entries.values()
                 if e.process_id == child.process_id and ":turn-" in e.usage_id]
    assert [parse_usage_id(u)["model"] for u in usage_ids] == ["budget/small"]
    assert parse_usage_id(usage_ids[0])["task"] == "research"


@requires_bwrap
def test_offline_replay_ranks_two_models_against_a_fixture_contract(tmp_path, monkeypatch):
    async def no_network(*args, **kwargs):
        raise AssertionError("replay must not call a provider")
    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)
    contract = Contract.from_json((FIXTURES / "routing_contract.json").read_text())
    prices = {"premium/big": Price(input=15.0, output=75.0, cache_read=1.5),
              "budget/small": Price(input=0.25, output=1.25, cache_read=0.03)}
    records = []
    for run in range(6):
        label = "premium/big" if run % 2 == 0 else "budget/small"
        writes_report = label == "premium/big" or run == 1          # the budget model misses report.md twice
        usage = {"input_tokens": 200, "output_tokens": 40, "cache_read_input_tokens": 1800}
        turns = [ModelTurn(tool_calls=(ToolCall("1", "workspace_fs", {
            "op": "write", "path": "report.md" if writes_report else "notes.md", "content": "findings"}),), usage=usage),
            ModelTurn(text="done", usage=usage)]
        model = ScriptedModel(turns)
        model.label = label
        executor, handle, path = local_executor(tmp_path, lambda request: model, prices=prices, name=f"ws{run}",
                                                process=f"p{run}")
        request = ExecutionRequest(f"p{run}", "a", ProcessSpec("research", "harness", metadata={
            "harness": {"task_class": "research"}}), handle.workspace_id, path)

        async def go():
            await executor.start(request)
            return await executor.collect_result("a")
        assert asyncio.run(go()).status == OutcomeStatus.COMPLETED
        log = path / TELEMETRY_DIR / "a.jsonl"
        records += [TurnTelemetry.from_json(line) for line in log.read_text().splitlines()]

    scores = replay(records, contract=contract)
    assert [s.key for s in scores] == ["premium/big", "budget/small"]
    assert (scores[0].approval_rate, scores[1].approval_rate) == (1.0, pytest.approx(1 / 3))
    assert scores[0].mean_cost_usd > scores[1].mean_cost_usd and scores[0].mean_cache_hit_ratio == 0.9
    verdict = evaluation(scores)
    assert verdict.status == "ok" and verdict.comparisons == (("premium/big", "budget/small", 1),)
    # The kernel's verification, when known, overrides the offline contract check.
    flipped = replay(records, contract=contract, verdicts={f"p{i}": i % 2 == 1 for i in range(6)})
    assert [s.key for s in flipped] == ["budget/small", "premium/big"]
    # The same telemetry is recoverable from the worker.usage events the kernel journals.
    events = [{"process_id": r.process_id, "attempt_id": r.attempt_id,
               "data": {"usage_id": r.usage_id, "values": {**r.usage, "cost_microusd": round(r.cost_usd * 1e6)}}}
              for r in records]
    rebuilt = from_usage_events(events)
    assert [(r.model, r.task_class, r.cache_hit_ratio) for r in rebuilt] == \
        [(r.model, r.task_class, round(r.cache_hit_ratio, 3)) for r in records]
