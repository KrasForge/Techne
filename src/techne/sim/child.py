"""The guarded child interpreter that runs an experiment's model code (SIM-01).

It runs as ``python -I -m techne.sim.child <manifest> <node_id|*>``. Before the model module is
imported, it closes off every source of hidden state:

- An audit hook allows opening only the declared inputs, the model file and the read-only Python
  runtime. Writes, sockets and subprocesses are refused.
- Wall-clock reads (``time.time``, ``datetime.now``, ...), the module-global ``random`` functions,
  ``os.urandom`` and ``uuid`` randomness all raise.

Any of them aborts the run with ``nondeterministic_experiment_input``. The only randomness the model
gets is the seeded ``random.Random`` passed to it. Results go to stdout as canonical JSON.
"""

import datetime
import json
import os
import random
import sys
import sysconfig
import time
import types
import uuid
from pathlib import Path
from typing import Any


class NondeterministicInput(RuntimeError):
    pass


def _deny(what: str) -> Any:
    def raiser(*args: Any, **kwargs: Any) -> Any:
        raise NondeterministicInput(f"undeclared nondeterminism: {what}")
    return raiser


class _GuardedDateTime(datetime.datetime):
    @classmethod
    def now(cls, tz: Any = None) -> Any:
        raise NondeterministicInput("undeclared nondeterminism: datetime.now")

    @classmethod
    def utcnow(cls) -> Any:
        raise NondeterministicInput("undeclared nondeterminism: datetime.utcnow")

    @classmethod
    def today(cls) -> Any:
        raise NondeterministicInput("undeclared nondeterminism: datetime.today")


class _GuardedDate(datetime.date):
    @classmethod
    def today(cls) -> Any:
        raise NondeterministicInput("undeclared nondeterminism: date.today")


def guard(allowed: set[str]) -> None:
    sys.dont_write_bytecode = True  # importing the model must not write a .pyc (writes are denied)
    roots = {os.path.realpath(p) for p in (sys.prefix, sys.base_prefix, sysconfig.get_paths()["stdlib"],
                                           sysconfig.get_paths()["purelib"], sysconfig.get_paths()["platlib"])}
    roots |= {os.path.realpath(os.path.dirname(os.path.dirname(__file__)))}  # the techne package itself
    for name in ("time", "time_ns", "monotonic", "monotonic_ns", "perf_counter", "perf_counter_ns", "process_time",
                 "localtime", "gmtime", "ctime", "asctime"):
        setattr(time, name, _deny(f"time.{name}"))
    datetime.datetime = _GuardedDateTime  # type: ignore[misc]
    datetime.date = _GuardedDate  # type: ignore[misc]
    for name in ("random", "randint", "randrange", "uniform", "gauss", "normalvariate", "choice", "choices", "shuffle",
                 "sample", "seed", "getrandbits", "betavariate", "expovariate", "triangular", "lognormvariate"):
        setattr(random, name, _deny(f"random.{name} (use the seeded rng argument)"))
    os.urandom = _deny("os.urandom")
    random._urandom = os.urandom  # type: ignore[attr-defined]
    uuid.uuid4 = _deny("uuid.uuid4")
    uuid.uuid1 = _deny("uuid.uuid1")

    def hook(event: str, args: tuple[Any, ...]) -> None:
        if event == "open":
            path, mode = args[0], args[1]
            if isinstance(path, int):
                return
            real = os.path.realpath(os.fsdecode(path))
            writing = isinstance(mode, str) and any(c in mode for c in "wax+")
            if writing or not (real in allowed or any(real.startswith(r + os.sep) for r in roots)):
                raise NondeterministicInput(f"undeclared file access: {real}")
        elif event.startswith(("socket.", "subprocess.", "os.system", "os.exec", "os.posix_spawn", "os.fork")):
            raise NondeterministicInput(f"undeclared side channel: {event}")
    sys.addaudithook(hook)


def main() -> int:
    manifest_path, selection = Path(sys.argv[1]).resolve(), sys.argv[2]
    from techne.sim.manifest import load

    experiment = load(manifest_path)
    experiment.verify_pins()
    model_path = (experiment.root / experiment.data["model"]["path"]).resolve()
    inputs = {i["name"]: (experiment.root / i["path"]).read_bytes() for i in experiment.data.get("inputs", [])}
    nodes = [n for n in experiment.nodes() if selection in ("*", n["node_id"])]
    guard({str(model_path)})
    try:
        # Compiled from the pinned source directly: no bytecode cache is read or written.
        module = types.ModuleType("experiment_model")
        module.__file__ = str(model_path)
        exec(compile(model_path.read_bytes(), str(model_path), "exec"), module.__dict__)
        run = getattr(module, experiment.data["model"]["entrypoint"])
        results = {n["node_id"]: run(dict(n["params"]), random.Random(n["seed"]), dict(inputs)) for n in nodes}
        aggregate = None
        if experiment.data["model"].get("aggregate") and selection == "*":
            aggregate = getattr(module, experiment.data["model"]["aggregate"])(results)
        payload = {"results": results, "aggregate": aggregate}
        sys.stdout.write(json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False))
        return 0
    except NondeterministicInput as exc:
        sys.stdout.write(json.dumps({"error": "nondeterministic_experiment_input", "detail": str(exc)}))
        return 3


if __name__ == "__main__":
    sys.exit(main())
