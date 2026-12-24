"""``techne run`` and ``techne resume``: one agent run on this machine, without a Praxis kernel (TECHNE-208).

The person at the command line stands in for the kernel: ``--grant`` and the chosen profile are the whole
authority of the run. Everything else is the worker's own executor: the sandbox, the 2 KiB limit, the scrubber,
the ceilings and the ledger. The state directory holds ``worker.db``, the manifest of every run, and its
``techne.session-v2`` document, which is rewritten after every model or tool step.
"""

import asyncio
import fcntl
import json
import os
import re
import signal
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from praxis.executors.outcomes import Outcome
from praxis.executors.protocol import ExecutionRequest
from praxis.kernel.spec import ProcessSpec
from praxis.storage.sqlite import SQLiteStore
from praxis.workspaces.protocol import WorkspaceHandle

from praxis_harness.checkpoint import CheckpointStore
from praxis_harness.cli import WorkerConfig
from praxis_harness.executor import AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.ledger import TurnLedger
from praxis_harness.metrics import HarnessMetrics
from praxis_harness.playbooks import PlaybookLibrary
from praxis_harness.profiles import ProfileLibrary
from praxis_harness.providers.registry import model_factory
from praxis_harness.routing import RouteTable

PROCESS_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
DATABASE = "worker.db"  # a worker's data_dir can be read with the same commands


class LocalError(ValueError):
    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def default_state() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "techne"


def open_ledger(state: Path) -> TurnLedger:
    if not (state / DATABASE).is_file():
        raise LocalError("state_not_found", str(state))
    return TurnLedger(SQLiteStore(state / DATABASE))


def parse_grant(text: str) -> dict[str, Any]:
    resource, _, rest = text.partition(":")
    action, _, scope = rest.partition(":")
    if not resource or not action or not scope:
        raise LocalError("invalid_grant", f"{text!r} is not <resource>:<action>:<scope>")
    return {"resource": resource, "actions": action.split(","), "scope": scope}


@dataclass(frozen=True)
class LocalRun:
    """What a run was started with. ``resume`` reads it back, so that the frozen head comes out the same."""

    process_id: str
    objective: str
    workspace: str
    config: str
    harness: dict[str, Any]
    inputs: dict[str, Any]
    grants: list[dict[str, Any]]

    @staticmethod
    def path(state: Path, process_id: str) -> Path:
        if not PROCESS_ID.fullmatch(process_id):
            raise LocalError("invalid_process_id", process_id[:80])
        return state / "runs" / f"{process_id}.json"

    def save(self, state: Path) -> None:
        target = self.path(state, self.process_id)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            with target.open("x") as handle:
                json.dump(self.__dict__, handle, indent=1, sort_keys=True)
        except FileExistsError:
            raise LocalError("process_exists", f"{self.process_id}: use techne resume") from None

    @classmethod
    def load(cls, state: Path, process_id: str) -> "LocalRun":
        try:
            return cls(**json.loads(cls.path(state, process_id).read_text()))
        except FileNotFoundError:
            raise LocalError("process_not_found", process_id) from None


class _Directory:
    """The user's own directory in place of a kernel's staging workspaces."""

    def __init__(self, root: Path):
        self.root = root

    def path_for(self, handle: WorkspaceHandle, process_id: str) -> Path:
        return self.root


def plan(config: WorkerConfig, config_path: Path, state: Path, workspace: Path, objective: str, *,
         process_id: str | None = None, harness: dict[str, Any] | None = None, inputs: dict[str, Any] | None = None,
         grants: list[dict[str, Any]] | None = None) -> LocalRun:
    root = workspace.resolve()
    if not root.is_dir():
        raise LocalError("workspace_not_found", str(workspace))
    if state.resolve().is_relative_to(root):
        raise LocalError("state_inside_workspace", "a run must not be able to change its own ledger")
    link = next((p for p in root.rglob("*") if p.is_symlink()), None)
    if link is not None:
        raise LocalError("workspace_symlink", f"{link}: a checkpoint cannot cover what a link points to")
    options = dict(harness or {})
    authority = list(grants or [])
    profile = ProfileLibrary.load(config.profiles_dir).resolve(options.get("profile"))
    if profile is not None:
        authority += profile.capabilities()
        options.setdefault("task_class", profile.task_class)
    authority += [{"resource": "executor", "actions": ["execute"], "scope": f"provider:{p.name}"} for p in config.providers]
    return LocalRun(process_id or uuid.uuid4().hex[:12], objective, str(root), str(config_path.resolve()), options,
                    dict(inputs or {}), authority)


async def drive(config: WorkerConfig, state: Path, run: LocalRun, *, resume: bool = False, phase: str | None = None,
                message: str | None = None, models: Any = None) -> Outcome:
    """Run until the end, a ceiling or a signal. The first signal pauses at the next turn boundary, the second
    ends the run at once; ``techne resume`` continues after either."""
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "runs" / f"{run.process_id}.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise LocalError("process_running", run.process_id) from None
        return await _drive(config, state, run, resume, phase, message, models)


async def _drive(config: WorkerConfig, state: Path, run: LocalRun, resume: bool, phase: str | None,
                 message: str | None, models: Any) -> Outcome:
    store = SQLiteStore(state / DATABASE)
    checkpoints = CheckpointStore(store)
    ledger = TurnLedger(store)
    profiles = ProfileLibrary.load(config.profiles_dir)
    if phase is not None:
        profile = profiles.resolve(run.harness.get("profile"))
        if profile is None or phase not in profile.phases:
            raise LocalError("unknown_phase", phase)
        checkpoints.attach(run.process_id, {"phase": phase})
    if message is not None:
        checkpoints.steer(run.process_id, message)

    def write_session(process_id: str) -> None:
        target = state / "sessions" / f"{process_id}.json"
        target.parent.mkdir(mode=0o700, exist_ok=True)
        partial = target.with_suffix(".partial")
        partial.write_text(json.dumps(ledger.session(process_id), indent=1, sort_keys=True) + "\n")
        os.replace(partial, target)

    executor = AgentExecutor(
        _Directory(Path(run.workspace)), Fence(1),
        models or model_factory({p.name: p for p in config.providers}, config.default_model,
                                RouteTable(dict(config.routes)) if config.routes else None),
        connectors={c.name: c for c in config.connectors}, checkpoints=checkpoints,
        playbooks=PlaybookLibrary.load(config.playbooks), prices=dict(config.prices), scrubber=config.scrubber(),
        metrics=HarnessMetrics(), limits=config.limits, profiles=profiles, keep_artifacts=None, on_step=write_session,
        unreviewed=True)
    attempt = uuid.uuid4().hex
    harness = {**run.harness, "resume": True} if resume else run.harness
    request = ExecutionRequest(run.process_id, attempt, ProcessSpec(run.objective, "harness", inputs=run.inputs,
                                                                    metadata={"harness": harness}),
                               run.process_id, Path(run.workspace), authority_json=json.dumps(run.grants))
    control = await executor.start(request)
    if not control.applied:
        raise LocalError(control.reason)
    loop = asyncio.get_running_loop()
    asked: list[asyncio.Task[Any]] = []

    def interrupted() -> None:
        if asked:
            asked.append(loop.create_task(executor.cancel(attempt)))
        else:
            executor.pause(attempt)
            asked.append(loop.create_task(asyncio.sleep(0)))

    for number in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(number, interrupted)
    try:
        return await executor.collect_result(attempt)
    finally:
        for number in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(number)
