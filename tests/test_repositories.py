"""A public repository in the workspace of a run: who may have which, and that its code never travels to the kernel."""

import asyncio
import os
import subprocess
import time
from pathlib import Path

import pytest
from praxis.executors.outcomes import OutcomeStatus
from praxis.executors.protocol import ExecutionRequest
from praxis.kernel.spec import ProcessSpec
from praxis.storage.sqlite import SQLiteStore
from praxis.workspaces.local import LocalWorkspaces

from praxis_harness.checkpoint import CheckpointStore
from praxis_harness.executor import AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall
from praxis_harness.profiles import ProfileLibrary
from praxis_harness.repositories import KEEP_S, Repositories, parse

from conftest import requires_bwrap

DONE = ModelTurn(text="done")
FULL = {"name": "Kras/tool", "ref": "main"}


def run(argv, cwd):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *argv], cwd=cwd, check=True, capture_output=True)


class Bench:
    def __init__(self, tmp_path, **options):
        source = tmp_path / "server" / "Kras" / "tool.git"
        source.mkdir(parents=True)
        run(["init", "-q", "-b", "main"], source)
        (source / "a.py").write_text("x = 1\n")
        (source / "link").symlink_to("/etc/passwd")
        run(["add", "-A"], source)
        run(["commit", "-qm", "one"], source)
        self.source = source
        self.workspaces = LocalWorkspaces(tmp_path / "ws")
        self.store = CheckpointStore(SQLiteStore(tmp_path / "harness.db"))
        self.repositories = Repositories(tmp_path / "waiting", ("Kras/*",), f"file://{tmp_path}/server", **options)

    def go(self, turns, attempt="a", resume=False, repository=FULL, pause_after=None, repositories=True, **harness):
        """Each attempt has a new workspace, as from the kernel. Returns the outcome, its workspace and the model."""
        slow = pause_after is not None

        class Model(ScriptedModel):
            async def complete(self, system, tools, messages):
                await asyncio.sleep(0.05 if slow else 0)
                return await super().complete(system, tools, messages)
        model, handle = Model(turns), self.workspaces.create("p")
        path = self.workspaces.path_for(handle, "p")
        executor = AgentExecutor(self.workspaces, Fence(1), lambda request: model, checkpoints=self.store,
                                 repositories=self.repositories if repositories else None)
        metadata = {"harness": {"repository": repository, **harness, **({"resume": True} if resume else {})}}
        request = ExecutionRequest("p", attempt, ProcessSpec("change it", "harness", metadata=metadata), handle.workspace_id, path)

        async def all_of_it():
            control = await executor.start(request)
            if not control.applied:
                return control.reason
            while slow and len(model.calls) < pause_after:
                await asyncio.sleep(0.001)
            if slow:
                executor.pause(attempt)
            return await executor.collect_result(attempt)
        return asyncio.run(all_of_it()), path, model


def shell(command):
    return ModelTurn(tool_calls=(ToolCall(command[:20], "workspace_exec", {"argv": ["sh", "-c", command]}),))


def answers(model):
    return " ".join(str(m["content"]) for m in model.calls[-1] if m["role"] == "tool")


@requires_bwrap
def test_a_run_finds_the_code_and_hands_back_none_of_it(tmp_path):
    bench = Bench(tmp_path)
    outcome, path, model = bench.go([shell("cd repo && echo 'x = 2' > a.py && git diff && test ! -L link && echo plain-link"), DONE])
    assert outcome.status == OutcomeStatus.COMPLETED
    assert '"path": "repo"' in model.calls[0][0]["content"]
    assert "+x = 2" in answers(model) and "plain-link" in answers(model)
    assert not (path / "repo").exists() and not (tmp_path / "waiting" / "p").exists()
    assert (bench.source / "a.py").read_text() == "x = 1\n"


@requires_bwrap
def test_a_paused_run_goes_on_with_its_changes_in_another_workspace(tmp_path):
    bench = Bench(tmp_path)
    outcome, path, _ = bench.go([shell("echo 'x = 3' > repo/a.py"), shell("sleep 0.2"), shell("true"), shell("false")], pause_after=1)
    assert outcome.reason == "harness_paused" and not (path / "repo").exists()
    outcome, path, model = bench.go([shell("cat repo/a.py; git -C repo log --oneline"), DONE], attempt="b", resume=True)
    assert outcome.status == OutcomeStatus.COMPLETED, outcome
    assert "x = 3" in answers(model) and "one" in answers(model)
    assert not (path / "repo").exists() and not (tmp_path / "waiting" / "p").exists()


@pytest.mark.parametrize("repository, reason", [
    ({"name": "Other/tool"}, "repository_not_allowed"), ({"name": "Kras/../../etc"}, "invalid_repository"),
    ({"name": "Kras/tool", "ref": "--upload-pack=x"}, "invalid_repository"), ({"name": "Kras/tool", "url": "x"}, "invalid_repository"),
    ("Kras/tool", "invalid_repository")])
@requires_bwrap
def test_what_may_not_be_asked_for(tmp_path, repository, reason):
    assert Bench(tmp_path).go([DONE], repository=repository)[0] == reason


@requires_bwrap
def test_neither_a_restricted_enclave_nor_a_worker_without_the_setting_fetches(tmp_path):
    bench = Bench(tmp_path)
    assert bench.go([DONE], enclave="pdk_nda_airgap")[0] == "repository_not_allowed"
    assert bench.go([DONE], repositories=False)[0] == "repository_not_allowed"


@requires_bwrap
def test_a_repository_that_cannot_be_had_ends_the_run_before_the_model(tmp_path):
    bench = Bench(tmp_path)
    for repository, why in (({"name": "Kras/none"}, "not_found_or_not_public"), ({"name": "Kras/tool", "ref": "gone"}, "not_found_or_not_public")):
        outcome, _, model = bench.go([DONE], repository=repository, attempt=str(repository))
        assert (outcome.status, outcome.reason, outcome.stderr) == (OutcomeStatus.FAILED, "harness_repository_unavailable", why)
        assert model.calls == []
    small = Bench(tmp_path / "small", max_mb=0)
    assert small.go([DONE])[0].stderr == "too_large"


def test_code_that_nobody_comes_back_for_is_forgotten(tmp_path):
    repositories = Repositories(tmp_path / "waiting")
    for name in ("old", "new"):
        (tmp_path / name / "repo").mkdir(parents=True)
        repositories.put_aside(name, tmp_path / name, again=True)
    os.utime(tmp_path / "waiting" / "old", (0, time.time() - KEEP_S - 60))
    repositories.sweep()
    assert [p.name for p in (tmp_path / "waiting").iterdir()] == ["new"]


def test_the_configuration():
    assert parse(None, Path("d")) is None
    assert parse({"allow": ["Kras/*"]}, Path("d")) == Repositories(Path("d/repositories"), ("Kras/*",))
    for wrong in ({}, {"allow": []}, {"allow": ["*"]}, {"allow": ["a/b"], "url": "http://x"}, {"allow": ["a/b"], "url": "https://u:p@x"},
                  {"allow": ["a/b"], "token": "x"}):
        with pytest.raises(ValueError):
            parse(wrong, Path("d"))


def test_the_catalogue_says_what_a_playbook_lacks_on_this_worker():
    profiles = ProfileLibrary.load(Path(__file__).parent.parent / "profiles")
    entries = {p["command"]: p for p in profiles.catalogue({"noesis"}, ("Kras/*",))["playbooks"]}
    assert entries["/implement"]["missing"] == [] and entries["/implement"]["repositories"] == ["Kras/*"]
    assert entries["/plan-cycle"]["missing"] == ["chora", "logos", "modulo"] and entries["/doc-repo"]["missing"] == []
    entries = {p["command"]: p for p in profiles.catalogue({"noesis"}, (), ["noesis/claims", "noesis/coverage"])["playbooks"]}
    assert entries["/doc-repo"]["missing"] == ["noesis"] and entries["/implement"]["missing"] == []
    assert "missing" not in profiles.catalogue()["playbooks"][0]
