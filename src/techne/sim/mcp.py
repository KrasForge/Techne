"""SIM-04 MCP workbench: ``python -m techne.sim.mcp --workspace DIR --noesis-series DIR``.

Four tools for Techne:

- ``define_experiment``: write a pinned ``sweep.v1`` (model source, distributions, interventions,
  outcomes, seed, budget). Its Noesis inputs are snapshotted by ``(series_id, as_of)`` (SIM-02).
- ``run_sweep``: run it under its budget (SIM-03) and return the status and run id.
- ``compare_interventions``: delta intervals per intervention and the top sensitivity drivers.
- ``export_figure``: render a ``figure-bundle.v1`` from a converged sweep into a COMPOSE project.
  It copies the run bundle to ``.compose/runs/`` and embeds the figure as a ``derived_figure``
  block, through COMPOSE-04's ``patch_block``.

Everything is written inside the staging Workspace. A contract error comes back as
``{"error", "detail"}``.
"""

import argparse
import json
import re
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from techne.contract import ContractError, pretty, sha256_bytes
from techne.sim.series import FixtureNoesisSeries, build_inputs

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


class Workbench:
    def __init__(self, workspace: Path, series: FixtureNoesisSeries):
        self.workspace = workspace.resolve()
        self.series = series
        self.store = self.workspace / ".techne" / "sim-store"

    def _dir(self, name: str) -> Path:
        if not NAME.fullmatch(name):
            raise ContractError("invalid_sweep", f"experiment name {name!r}")
        return self.workspace / "experiments" / name

    def _run(self, name: str) -> dict[str, Any]:
        from techne.sim.sweep import load_spec, run_id

        path = self.store / "sweeps" / run_id(load_spec(self._dir(name) / "sweep.json")) / "run-bundle.json"
        if not path.is_file():
            raise ContractError("run_not_found", f"run_sweep {name} first")
        bundle: dict[str, Any] = json.loads(path.read_text())
        return bundle

    def define_experiment(self, name: str, model_source: str, parameters: dict[str, Any],
                          interventions: list[dict[str, Any]], outcomes: list[str], root_seed: int,
                          budget: dict[str, int], convergence: dict[str, float], sampler: str = "latin_hypercube",
                          inputs: list[dict[str, str]] | None = None) -> dict[str, Any]:
        from techne.sim.sweep import load_spec, run_id

        root = self._dir(name)
        root.mkdir(parents=True, exist_ok=True)
        (root / "model.py").write_text(model_source)
        entries = build_inputs(self.series, [(i["name"], i["series_id"], i["as_of"]) for i in inputs or []],
                               root / "inputs") if inputs else []
        spec: dict[str, Any] = {
            "schema": "sweep.v1", "sweep_id": name,
            "model": {"path": "model.py", "entrypoint": "simulate", "sha256": sha256_bytes(model_source.encode())},
            "parameters": parameters, "sampler": sampler, "interventions": interventions, "outcomes": outcomes,
            "prng": {"algorithm": "mt19937", "root_seed": root_seed}, "budget": budget, "convergence": convergence}
        if entries:
            spec["inputs"] = [{"name": e["name"], "path": f"inputs/{e['path']}", "sha256": e["sha256"]} for e in entries]
        (root / "sweep.json").write_bytes(pretty(spec))
        load_spec(root / "sweep.json")  # closed-schema validation and pin check now, not at run time
        return {"spec": f"experiments/{name}/sweep.json", "run_id": run_id(spec),
                "inputs": [{k: e[k] for k in ("name", "series_id", "as_of", "vintage", "sha256")} for e in entries]}

    def run_sweep(self, name: str) -> dict[str, Any]:
        from techne.sim.sweep import run_sweep

        bundle = run_sweep(self._dir(name) / "sweep.json", self.store)
        return {"run_id": bundle["run_id"], "status": bundle["status"], "samples_done": bundle["samples_done"],
                "sample_budget": bundle["sample_budget"]}

    def compare_interventions(self, name: str) -> dict[str, Any]:
        bundle = self._run(name)
        return {"run_id": bundle["run_id"], "status": bundle["status"],
                "deltas": {i: {o: {k: round(v, 4) for k, v in s.items() if k in ("mean", "q05", "q50", "q95")}
                               for o, s in outcomes.items()} for i, outcomes in bundle["deltas"].items()},
                "top_drivers": {k: v[0] for k, v in bundle["sensitivity"].items()}}

    def export_figure(self, name: str, outcome: str, project: str, block_id: str, asset_id: str,
                      caption: str) -> dict[str, Any]:
        from techne.compose.authoring import Authoring
        from techne.compose.citations import FixtureNoesis
        from techne.sim.figures import figure_from_sweep

        bundle = self._run(name)
        project_root = (self.workspace / project).resolve()
        if not project_root.is_relative_to(self.workspace):
            raise ContractError("invalid_project", project)
        relative = f"figures/{asset_id}.svg"
        figure = figure_from_sweep(bundle, outcome, self._dir(name), project_root / relative)
        runs = project_root / ".compose" / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / f"{bundle['run_id']}.json").write_bytes(pretty(bundle))
        authoring = Authoring(project_root, self.workspace, FixtureNoesis(self.workspace / ".none"))
        patched = authoring.patch_block(block_id, role="derived_figure", asset=asset_id, caption=caption, new_assets={
            asset_id: {"path": relative, "media_type": "image/svg+xml", "sha256": figure["svg_sha256"]}})
        return {"svg": f"{project}/{relative}", "svg_sha256": figure["svg_sha256"],
                "figure_bundle": f"{project}/{relative}.bundle.json", "run_id": bundle["run_id"],
                "seed": figure["seed"], "inputs": figure["inputs"], "composition_sha256": patched["composition_sha256"]}


def build(workbench: Workbench) -> FastMCP:
    server = FastMCP("techne-sim")

    def safe(call: Any) -> dict[str, Any]:
        try:
            result: dict[str, Any] = call()
            return result
        except ContractError as exc:
            return {"error": exc.code, "detail": exc.detail}

    @server.tool()
    def define_experiment(name: str, model_source: str, parameters: dict[str, Any], interventions: list[dict[str, Any]],
                          outcomes: list[str], root_seed: int, budget: dict[str, int], convergence: dict[str, float],
                          sampler: str = "latin_hypercube", inputs: list[dict[str, str]] | None = None) -> dict[str, Any]:
        """Define a pinned sweep.v1. inputs: [{name, series_id, as_of}] snapshotted from Noesis by vintage."""
        return safe(lambda: workbench.define_experiment(name, model_source, parameters, interventions, outcomes,
                                                        root_seed, budget, convergence, sampler, inputs))

    @server.tool()
    def run_sweep(name: str) -> dict[str, Any]:
        """Run baseline vs interventions until convergence or the sample budget."""
        return safe(lambda: workbench.run_sweep(name))

    @server.tool()
    def compare_interventions(name: str) -> dict[str, Any]:
        """Delta intervals per intervention and outcome, plus the top sensitivity driver of each."""
        return safe(lambda: workbench.compare_interventions(name))

    @server.tool()
    def export_figure(name: str, outcome: str, project: str, block_id: str, asset_id: str, caption: str) -> dict[str, Any]:
        """Render a verified figure-bundle.v1 from a converged sweep and embed it as a derived_figure block."""
        return safe(lambda: workbench.export_figure(name, outcome, project, block_id, asset_id, caption))

    return server


def main() -> None:
    parser = argparse.ArgumentParser(prog="techne-sim-mcp")
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--noesis-series", type=Path, required=True)
    args = parser.parse_args()
    build(Workbench(args.workspace, FixtureNoesisSeries(args.noesis_series))).run()


if __name__ == "__main__":
    main()
