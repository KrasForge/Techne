"""Phase 4 exit gate: a native bug is found by running it backward in at most 8 tool calls, repaired, and published
only after the kernel's laplace-replay check tried the repair (docs/ROADMAP.md).

The model is scripted, but each step comes from what the tools answered: names, addresses, functions and lines are
read from the answers, and only the rules of the playbook are built in. Whether a real model does the same is not
tested here. Opt-in: LAPLACE_DIR is a built checkout of KrasForge/Laplace, and QEMU_ACCEL=kvm makes it fast.
"""

import asyncio
import json
import os
import re
import shutil
from pathlib import Path

import pytest
from praxis.kernel.authority import Authority
from praxis.kernel.capabilities import Resource
from praxis.kernel.runtime import Kernel
from praxis.kernel.spec import ProcessSpec
from praxis.remote.asgi import WorkerApplication
from praxis.remote.heartbeat import Heartbeats, RegistryRPC
from praxis.remote.placement import DistributedScheduler, WorkerPlacement, WorkerPlacementPolicy
from praxis.remote.workers import WorkerRegistry
from praxis.storage.sqlite import SQLiteStore
from praxis.validators.laplace import LaplaceReplayValidator
from praxis.workspaces.local import LocalWorkspaces
from praxis.workspaces.transaction import CanonicalDirectory

from praxis_harness.bridge import Connector
from praxis_harness.model import ModelTurn, ToolCall
from praxis_harness.profiles import ProfileLibrary
from praxis_harness.worker import HarnessWorker

from conftest import ASGITransport, requires_bwrap

pytestmark = [pytest.mark.laplace, requires_bwrap]
PROFILES = ProfileLibrary.load(Path(__file__).parents[1] / "profiles")
ACCEL = os.environ.get("QEMU_ACCEL", "tcg")

HEISENBUG_BUILD = """#!/bin/sh
set -e
export PATH
flags="-O2 -g -ffreestanding -fno-pic -fno-pie -fno-stack-protector -fno-omit-frame-pointer"
flags="$flags -fno-tree-loop-distribute-patterns -Iinclude"
gcc $flags -c -o heisenbug.o user/laplace/heisenbug.c
gcc $flags -c -o cov.o user/fuzzcov/laplace_cov.c
ld.bfd -nostdlib -static -z max-page-size=0x1000 -z noexecstack -T user/laplace/user.ld -o program heisenbug.o cov.o
rm heisenbug.o cov.o
"""
RACE_BUILD = """#!/bin/sh
export PATH
exec gcc -O1 -g -pthread -fuse-ld=bfd -o program race.c
"""
RACE = """#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>

#define ROUNDS 200

static volatile long balance;
static pthread_mutex_t balance_lock = PTHREAD_MUTEX_INITIALIZER;

static __attribute__((noinline)) void deposit(long amount) {
    long seen = balance;
    for (int fee = 0; fee < 100; fee++) __asm__ volatile("" : "+r"(seen));  /* work between the read and the write */
    seen += amount;
    balance = seen;
}

static void *teller(void *unused) {
    for (int i = 0; i < ROUNDS; i++) deposit(1);
    return unused;
}

static void must_hold(int ok) {
    if (!ok) abort();
}

int main(void) {
    pthread_t t[2];
    for (int i = 0; i < 2; i++) pthread_create(&t[i], 0, teller, 0);
    for (int i = 0; i < 2; i++) pthread_join(t[i], 0);
    printf("balance %ld of %d\\n", balance, 2 * ROUNDS);
    fflush(stdout);
    must_hold(balance == 2 * ROUNDS);
    return 0;
}
"""


def heisenbug(root: Path) -> None:
    laplace = Path(os.environ["LAPLACE_DIR"])
    for name in ("user/laplace/heisenbug.c", "user/laplace/ulib.h", "user/laplace/user.ld", "user/fuzzcov/laplace_cov.c",
                 "user/fuzzcov/laplace_cov.h", "include/laplace/syscalls.h", "include/laplace/fuzz.h"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(laplace / name, root / name)
    (root / "build.sh").write_text(HEISENBUG_BUILD)


def race(root: Path) -> None:
    (root / "race.c").write_text(RACE)
    (root / "build.sh").write_text(RACE_BUILD)


class Debugger:
    """Follows the playbook. ``source`` is the file to repair; ``check`` finds the failed check's value in its lines."""

    def __init__(self, source, options, check, repair=True):
        self.source, self.options, self.check, self.repair = source, options, check, repair
        self.steps = self.work()
        self.calls: list[tuple[str, str]] = []
        self.diagnosis: dict = {}
        self.found_after = 0

    async def complete(self, system, tools, messages):
        answers = [m["content"] for m in messages if m["role"] == "tool"]
        if answers:
            print("answer:", answers[-1][:1500])  # pytest shows these when a test fails
        try:
            step = self.steps.send(json.loads(answers[-1]) if self.calls else None)
        except StopIteration as end:
            return ModelTurn(text=end.value)
        except Exception as error:
            print("the model gave up:", repr(error)[:1500])  # the harness reports only harness_model_error
            raise
        name, arguments = step
        print("call:", name, json.dumps(arguments))
        self.calls.append((name, arguments.get("tool", "")))
        return ModelTurn(tool_calls=(ToolCall(f"c{len(self.calls)}", name, arguments),))

    @staticmethod
    def shell(command):
        return "workspace_exec", {"argv": ["/bin/sh", "-c", command], "timeout_s": 120}

    @staticmethod
    def laplace(tool, **arguments):
        return "invoke_capability", {"server": "laplace", "tool": tool, "arguments": arguments}

    def work(self):
        def text(answer):
            assert "error" not in answer if isinstance(answer, dict) else True, answer
            return answer if isinstance(answer, str) else json.dumps(answer)

        built = yield self.shell("sh build.sh")
        assert built["exit_code"] == 0, built
        opened = text((yield self.laplace("open_program", path="program", **self.options)))
        assert "it failed" in opened, opened
        failed = text((yield self.laplace("inspect_backtrace", locals=True)))
        lines = [int(n) for n in re.findall(rf"{re.escape(Path(self.source).name)}:(\d+)", failed)]
        last = max(lines)
        near = (yield self.shell(f"sed -n '{max(1, last - 6)},{last}p' {self.source}"))["stdout"]
        value = re.findall(self.check, near)[-1]
        address = re.search(r"0x[0-9a-f]+", text((yield self.laplace("evaluate", expression=f"&{value}"))))[0]
        size = 4 if "uint32_t" in value or value.startswith("g.") else 8
        hit = text((yield self.laplace("watch_last_write", addr=address, len=size)))
        assert "last write at" in hit, hit
        writer = text((yield self.laplace("inspect_backtrace", locals=True)))
        function, line = re.search(r"#0\s+(?:0x[0-9a-f]+ in )?(\w+) \(.*?:(\d+)", writer).groups()
        numbers = dict(re.findall(r"^(\w+) = (\d+)", writer, re.M))
        body = (yield self.shell(f"sed -n '{max(1, int(line) - 14)},{int(line)}p' {self.source}"))["stdout"]
        self.found_after = len(self.calls)
        self.diagnosis = {"value": value, "function": function, "numbers": numbers, "at": hit}
        if self.repair:
            edit = self.edit(body, function, numbers)
            done = yield self.shell(f"sed -i -E {edit} {self.source} && sh build.sh")
            assert done["exit_code"] == 0, done
            again = text((yield self.laplace("open_program", path="program", **self.options)))
            assert "broke it" in again, again
            exact = text((yield self.laplace("verify_replay")))
            assert "epochs_diverged=0" in exact, exact
        yield self.shell("rm program")
        return f"{function} wrote {value} at {hit}"

    def edit(self, body, function, numbers):
        """The playbook's two cases: an index of the array's size, or a read and a write that another thread can part."""
        index = re.search(r"(\w+) = \w+ % \((\w+) \+ 1\);", body)
        if index and index[1] in numbers:
            self.diagnosis["cause"] = f"{index[1]} = {numbers[index[1]]}, one past {index[2]}"
            return f"'s/% \\({index[2]} \\+ 1\\);.*/% {index[2]};/'"
        value = self.diagnosis["value"]
        read = re.search(rf"^( *)long (\w+) = {value};$", body, re.M)
        assert read and re.search(rf"^ *{value} = {read[2]};$", body, re.M), body
        self.diagnosis["cause"] = f"{value} is read and written back without a lock"
        lock = f"&{value}_lock".replace("&", "\\&")
        return (f"-e 's/^( *)(long {read[2]} = {value};)$/\\1pthread_mutex_lock({lock});\\n\\1\\2/' "
                f"-e 's/^( *)({value} = {read[2]};)$/\\1\\2\\n\\1pthread_mutex_unlock({lock});/'")


CASES = {
    "heisenbug": (heisenbug, "user/laplace/heisenbug.c", {"beside": ["noise", "noise"], "seeds": [1, 2], "stop_after": 8},
                  r"u_assert\((\S+) == "),
    "race": (race, "race.c", {"seeds": [1, 4]}, r"must_hold\((\w+) == "),
}


def attempt(tmp_path, case, *, repair=True, granted=True):
    make, source, options, check = CASES[case]
    laplace = Path(os.environ["LAPLACE_DIR"]).resolve() / "tools"
    environment = ("/usr/bin/env", f"QEMU_ACCEL={ACCEL}")
    model = Debugger(source, options, check, repair)
    profile = PROFILES.profiles["native-bug-fixer"]

    async def go():
        store = SQLiteStore(tmp_path / "kernel.db")
        registry = WorkerRegistry(store, lambda credential, worker_id: "operator")
        heartbeats = Heartbeats(registry, ttl_seconds=600)
        worker = HarnessWorker(
            "harness-1", tmp_path / "worker", ASGITransport(WorkerApplication(RegistryRPC(heartbeats)), "reg"), "kernel",
            lambda request: model, heartbeat_seconds=0.05, lease_seconds=60, profiles=PROFILES,
            connectors={"laplace": Connector("laplace", "stdio", discovery="live", command=(
                *environment, str(laplace / "laplace-mcp"), "--workspace", "{workspace}"))})
        await worker.register()
        await worker.heartbeat()
        kernel = Kernel(
            store, LocalWorkspaces(tmp_path / "controller"), {},
            authority=Authority(execution_defaults=frozenset({"harness"})),
            validators={"laplace-replay": LaplaceReplayValidator((*environment, str(laplace / "laplace-check")), allow_build=True)})
        canonical = CanonicalDirectory(tmp_path / "canonical")
        make(canonical.pointer.resolve())
        before = canonical.pointer.resolve()
        process = kernel.create(ProcessSpec(
            f"{source} fails now and then: find out why and repair it", "harness",
            metadata={"harness": {"profile": profile.name}},
            contract={"required_outputs": [source], "validators": [{
                "check_id": "repair", "validator": "laplace-replay", "parameters": {
                    "build": ["/bin/sh", "build.sh"], "target": "program", "run_seconds": 120, **options}}]}),
            canonical=canonical)
        kernel.authority.issue(process.process_id, Resource.WORKSPACE, frozenset({"commit"}), process.process_id)
        kernel.authority.issue(process.process_id, Resource.FILESYSTEM, frozenset({"read", "write"}), str(canonical.root))
        for capability in profile.capabilities() if granted else ():
            kernel.authority.issue(process.process_id, Resource.EXECUTOR, frozenset(capability["actions"]), capability["scope"])
        scheduler = DistributedScheduler(kernel, WorkerPlacement(heartbeats), lambda w: ASGITransport(worker.app(), "kernel"))
        outcome = await asyncio.wait_for(scheduler.run(process.process_id, WorkerPlacementPolicy("harness")), 600)
        await worker.stop()
        after = canonical.pointer.resolve()
        return outcome, kernel.processes[process.process_id], before, after
    outcome, process, before, after = asyncio.run(go())
    return model, outcome, process, (before / source).read_text(), (after / source).read_text(), before != after


@pytest.mark.parametrize("case", sorted(CASES))
def test_the_cause_is_found_in_8_calls_and_the_tried_repair_is_published(tmp_path, case):
    model, outcome, process, before, after, moved = attempt(tmp_path, case)
    assert outcome.status.value == "completed", (outcome, model.calls)
    assert model.found_after <= 8, model.calls
    found = model.diagnosis
    if case == "heisenbug":
        assert (found["value"], found["function"], found["numbers"]["slot"]) == ("g.batch_limit", "produce", "64"), found
        assert "% (SLOTS + 1)" in before and "% (SLOTS + 1)" not in after
    else:
        assert (found["value"], found["function"]) == ("balance", "deposit"), found
        assert "pthread_mutex_lock(" not in before and "pthread_mutex_lock(&balance_lock);" in after
    assert process.state.value == "completed" and moved, process


def test_a_repair_that_was_not_made_is_not_published(tmp_path):
    model, outcome, process, before, after, moved = attempt(tmp_path, "race", repair=False)
    assert model.diagnosis and process.state.value == "failed"
    assert before == after and not moved


def test_without_the_capability_there_is_no_laplace(tmp_path):
    model, outcome, process, _, _, moved = attempt(tmp_path, "race", granted=False)
    assert model.calls == [("workspace_exec", ""), ("invoke_capability", "open_program")] and not model.diagnosis
    assert process.state.value == "failed" and not moved
