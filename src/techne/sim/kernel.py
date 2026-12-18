"""The seeded experiment kernel and ``run-bundle.v1`` (SIM-01).

``run(manifest)`` checks every pin, runs the model in a fresh guarded interpreter
(``python -I -m techne.sim.child``, see ``techne.sim.child``) and writes one immutable bundle to
``<store>/runs/<run_id>/run-bundle.json``. The bundle holds the manifest, each DAG node's
parameters, derived seed, outputs and output checksum, the optional aggregate, and a summary
checksum. The write is write-once: re-running the same experiment must reproduce the bundle byte
for byte (otherwise ``non_reproducible_artifact``), and a different experiment gets a different
``run_id`` and never overwrites another run.

``process_graph`` describes the same run as Praxis process nodes, one ``LocalProcessExecutor``
argv per grid point, so a ProcessGraph can schedule and isolate them under its own budgets.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from techne.contract import ContractError, canonical, pretty, sha256_bytes, write_once
from techne.sim.manifest import Experiment, load

RUN_BUNDLE = "run-bundle.v1"


def _child(manifest: Path, selection: str, timeout: float) -> dict[str, Any]:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8"}
    result = subprocess.run([sys.executable, "-I", "-m", "techne.sim.child", str(manifest), selection],
                            capture_output=True, text=True, timeout=timeout, env=env, cwd=manifest.parent)
    try:
        payload: dict[str, Any] = json.loads(result.stdout)
    except ValueError:
        raise ContractError("experiment_failed", result.stderr[-2000:]) from None
    if "error" in payload:
        raise ContractError(payload["error"], payload.get("detail", ""))
    if result.returncode != 0:
        raise ContractError("experiment_failed", result.stderr[-2000:])
    return payload


def bundle_for(experiment: Experiment, payload: dict[str, Any]) -> dict[str, Any]:
    nodes = []
    for node in experiment.nodes():
        output = payload["results"][node["node_id"]]
        nodes.append({**node, "outputs_sha256": sha256_bytes(canonical(output))})
    checksums = {n["node_id"]: n["outputs_sha256"] for n in nodes}
    if payload.get("aggregate") is not None:
        checksums["aggregate"] = sha256_bytes(canonical(payload["aggregate"]))
    return {"schema": RUN_BUNDLE, "run_id": experiment.run_id, "experiment_sha256": experiment.sha256,
            "experiment": experiment.data, "nodes": nodes, "outputs": payload["results"],
            "aggregate": payload.get("aggregate"), "checksums": checksums,
            "summary_sha256": sha256_bytes(canonical(checksums)), "status": "converged"}


def run(manifest_path: Path, store: Path, *, timeout: float = 600.0) -> dict[str, Any]:
    experiment = load(manifest_path)
    experiment.verify_pins()
    payload = _child(manifest_path.resolve(), "*", timeout)
    bundle = bundle_for(experiment, payload)
    target = store / "runs" / experiment.run_id / "run-bundle.json"
    write_once(target, pretty(bundle), code="non_reproducible_artifact")
    return bundle


def load_bundle(store: Path, run_id: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((store / "runs" / run_id / "run-bundle.json").read_text())
    return data


def verify_bundle(bundle: dict[str, Any]) -> None:
    """Checksums agree with the stored outputs and the run id with the embedded manifest."""
    from techne.sim.manifest import parse

    experiment = parse(bundle["experiment"], Path("."))
    if experiment.run_id != bundle["run_id"] or experiment.sha256 != bundle["experiment_sha256"]:
        raise ContractError("run_bundle_invalid", "run id does not match the embedded manifest")
    for node in bundle["nodes"]:
        if sha256_bytes(canonical(bundle["outputs"][node["node_id"]])) != node["outputs_sha256"]:
            raise ContractError("run_bundle_invalid", f"node {node['node_id']} outputs differ from their checksum")
    if sha256_bytes(canonical(bundle["checksums"])) != bundle["summary_sha256"]:
        raise ContractError("run_bundle_invalid", "summary checksum differs")


def process_graph(manifest_path: Path) -> list[dict[str, Any]]:
    """One Praxis ``LocalProcessExecutor`` node per grid point (argv, objective, metadata)."""
    experiment = load(manifest_path)
    return [{"node_id": n["node_id"], "objective": f"{experiment.experiment_id} node {n['node_id']}",
             "executor": "local", "argv": ["python", "-I", "-m", "techne.sim.child", str(manifest_path), n["node_id"]],
             "metadata": {"run_id": experiment.run_id, "seed": n["seed"], "params": n["params"]}}
            for n in experiment.nodes()]
