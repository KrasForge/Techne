"""``experiment.v1``: a closed manifest pinning everything a computational run depends on (SIM-01).

It pins the model code (path, entrypoint and SHA-256), the parameter grid and fixed parameters,
the PRNG algorithm and root seed, the dependency lockfile digest, and every input dataset by
digest. Paths are relative to the manifest. ``run_id`` derives from all of it, so a changed
parameter, code line, input or lockfile yields a distinct run.
"""

import hashlib
import itertools
import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from techne.contract import ContractError, canonical, closed, is_sha256, require, sha256_file

SCHEMA = "experiment.v1"
CODE = "invalid_experiment_manifest"
DRIFT = "nondeterministic_experiment_input"


def _relative(value: Any, where: str) -> str:
    require(isinstance(value, str) and value != "" and not PurePosixPath(value).is_absolute()
            and ".." not in PurePosixPath(value).parts, CODE, f"{where}: relative path required")
    return str(value)


@dataclass(frozen=True)
class Experiment:
    root: Path
    data: dict[str, Any]

    @property
    def experiment_id(self) -> str:
        return str(self.data["experiment_id"])

    @property
    def root_seed(self) -> int:
        return int(self.data["prng"]["root_seed"])

    def nodes(self) -> list[dict[str, Any]]:
        """The parameter grid expanded in sorted-name order; each point is one DAG node."""
        grid = self.data["parameters"].get("grid", {})
        names = sorted(grid)
        nodes = []
        for values in itertools.product(*(grid[n] for n in names)):
            params = {**self.data["parameters"].get("fixed", {}), **dict(zip(names, values))}
            node_id = hashlib.sha256(canonical(params)).hexdigest()[:16]
            seed = int(hashlib.sha256(f"{self.root_seed}:{node_id}".encode()).hexdigest()[:16], 16)
            nodes.append({"node_id": node_id, "params": params, "seed": seed})
        return nodes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(canonical(self.data)).hexdigest()

    @property
    def run_id(self) -> str:
        return "run_" + self.sha256[:32]

    def verify_pins(self) -> None:
        """Every pinned file must still have its digest; anything else is nondeterministic input."""
        model = self.data["model"]
        pinned = [("model", model["path"], model["sha256"])]
        if "dependencies" in self.data:
            pinned.append(("lockfile", self.data["dependencies"]["lockfile"], self.data["dependencies"]["sha256"]))
        pinned += [(f"input {i['name']}", i["path"], i["sha256"]) for i in self.data.get("inputs", [])]
        for label, path, digest in pinned:
            target = self.root / path
            if not target.is_file():
                raise ContractError(DRIFT, f"{label}: {path} is missing")
            if sha256_file(target) != digest:
                raise ContractError(DRIFT, f"{label}: {path} differs from its pinned sha256")


def parse(data: Any, root: Path) -> Experiment:
    closed(data, CODE, "experiment", {"schema", "experiment_id", "model", "parameters", "prng"},
           {"dependencies", "inputs", "description"})
    require(data["schema"] == SCHEMA, CODE, f"schema must be {SCHEMA}")
    require(isinstance(data["experiment_id"], str) and data["experiment_id"] != "", CODE, "experiment_id")
    model = closed(data["model"], CODE, "model", {"path", "entrypoint", "sha256"}, {"aggregate"})
    _relative(model["path"], "model.path")
    require(is_sha256(model["sha256"]), CODE, "model.sha256")
    params = closed(data["parameters"], CODE, "parameters", (), {"grid", "fixed"})
    for name, values in params.get("grid", {}).items():
        require(isinstance(values, list) and len(values) > 0 and len(values) == len(
            {json.dumps(v, sort_keys=True) for v in values}), CODE, f"parameters.grid.{name}")
    require(isinstance(params.get("fixed", {}), dict) and not set(params.get("fixed", {})) & set(params.get("grid", {})),
            CODE, "parameters.fixed overlaps the grid")
    prng = closed(data["prng"], CODE, "prng", {"algorithm", "root_seed"})
    require(prng["algorithm"] == "mt19937", CODE, "prng.algorithm must be mt19937 (Python's random.Random)")
    require(type(prng["root_seed"]) is int and prng["root_seed"] >= 0, CODE, "prng.root_seed")
    if "dependencies" in data:
        deps = closed(data["dependencies"], CODE, "dependencies", {"lockfile", "sha256"})
        _relative(deps["lockfile"], "dependencies.lockfile")
        require(is_sha256(deps["sha256"]), CODE, "dependencies.sha256")
    names = set()
    for entry in data.get("inputs", []):
        closed(entry, CODE, "inputs[]", {"name", "path", "sha256"})
        _relative(entry["path"], f"inputs.{entry['name']}")
        require(is_sha256(entry["sha256"]) and entry["name"] not in names, CODE, f"inputs.{entry['name']}")
        names.add(entry["name"])
    return Experiment(root.resolve(), dict(data))


def load(path: Path) -> Experiment:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ContractError(CODE, str(exc)) from None
    return parse(data, path.parent)
