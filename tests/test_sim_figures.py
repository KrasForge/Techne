"""SIM-04: verified figure/forecast bundles and the MCP workbench surface."""

import asyncio
import json
import sys

import pytest
from praxis.executors.outcomes import OutcomeStatus
from praxis.executors.protocol import ExecutionRequest
from praxis.kernel.proposals import parse_proposal
from praxis.kernel.spec import ProcessSpec
from praxis.workspaces.local import LocalWorkspaces

from praxis_harness.bridge import Connector
from praxis_harness.executor import AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall
from techne.compose.citations import FixtureNoesis, Project, audit, lock, verify_export
from techne.contract import ContractError
from techne.sim.figures import forecast_bundle, score_forecast, trace_figure
from techne.sim.mcp import Workbench
from techne.sim.series import FixtureNoesisSeries

from compose_fixtures import project, write_evidence
from conftest import requires_bwrap
from sim_fixtures import WORKBENCH_ARGS, release


def world(tmp_path, workspace):
    claims, series = tmp_path / "noesis-claims", tmp_path / "noesis-series"
    write_evidence(claims, "claim/pass-through-042")
    write_evidence(claims, "claim/perishables")
    release(series, "eu/imports", "2026-10-30", "EUR", [("2026Q1", 1000.0, 20.0), ("2026Q2", 1080.0, 25.0)])
    proj = Project(project(workspace / "essay"))
    lock(proj, FixtureNoesis(claims))
    return proj, claims, series


def sim(tool, arguments, n):
    return ModelTurn(tool_calls=(ToolCall(f"c{n}", "invoke_capability",
                                          {"server": "techne-sim", "tool": tool, "arguments": arguments}),))


def compose(tool, arguments, n):
    return ModelTurn(tool_calls=(ToolCall(f"c{n}", "invoke_capability",
                                          {"server": "techne-compose", "tool": tool, "arguments": arguments}),))


@requires_bwrap
def test_sweep_over_mcp_to_figure_to_draft_traces_pixel_to_claim_offline(tmp_path):
    workspaces = LocalWorkspaces(tmp_path / "ws")
    handle = workspaces.create("p")
    workspace = workspaces.path_for(handle, "p")
    proj, claims, series = world(tmp_path, workspace)
    model = ScriptedModel([
        sim("define_experiment", WORKBENCH_ARGS, 1),
        sim("run_sweep", {"name": "tariffs"}, 2),
        sim("compare_interventions", {"name": "tariffs"}, 3),
        sim("export_figure", {"name": "tariffs", "outcome": "retail_price", "project": "essay", "block_id": "fig-1",
                              "asset_id": "fig-sweep", "caption": "Retail price change under two tariff policies."}, 4),
        compose("audit_citations", {}, 5),
        compose("stage_publication", {"key": "tariff-essay-sim"}, 6),
        ModelTurn(text="figure embedded and staged")])
    connectors = {
        "techne-sim": Connector("techne-sim", "stdio", discovery="live", command=(
            sys.executable, "-m", "techne.sim.mcp", "--workspace", str(workspace), "--noesis-series", str(series))),
        "techne-compose": Connector("techne-compose", "stdio", discovery="live", command=(
            sys.executable, "-m", "techne.compose.mcp", "--project", str(proj.root), "--workspace", str(workspace),
            "--noesis", str(claims)))}
    grants = [{"resource": "executor", "actions": ["execute"], "scope": s} for s in ("mcp:techne-sim", "mcp:techne-compose")]
    executor = AgentExecutor(workspaces, Fence(1), lambda request: model, connectors=connectors)
    request = ExecutionRequest("p", "a", ProcessSpec("model the tariff policies and illustrate the essay", "harness"),
                               handle.workspace_id, workspace, authority_json=json.dumps(grants))

    async def go():
        assert (await executor.start(request)).applied
        return await executor.collect_result("a")
    outcome = asyncio.run(go())
    assert outcome.status == OutcomeStatus.COMPLETED, outcome
    defined, ran, compared, exported, audited, staged = \
        [json.loads(m["content"]) for m in model.calls[-1] if m["role"] == "tool"]
    assert defined["inputs"][0]["vintage"] == "2026-10-30"
    assert ran["status"] == "converged" and compared["top_drivers"]["tariff_25:retail_price"]["parameter"] == "pass_through"
    assert exported["seed"] == 42 and audited["clean"] is True, audited
    proposal = parse_proposal(staged["staged"], (workspace / staged["staged"]).read_text())
    release_dir = workspace / proposal.payload["metadata"]["release_export"]
    assert verify_export(release_dir, {}) == []

    # Offline, from the release export alone: pixels -> data rows -> run bundle -> seed and Noesis vintage.
    figure = release_dir / "figures" / "fig-sweep"
    svg = (figure / "figure.svg").read_bytes()
    bundle = json.loads((figure / "figure-bundle.json").read_text())
    run = json.loads((figure / "run-bundle.json").read_text())
    trace = trace_figure(svg, bundle, run)
    assert trace["verified"] and trace["seed"] == 42 and trace["status"] == "converged"
    assert trace["inputs"][0]["series_id"] == "eu/imports" and trace["inputs"][0]["vintage"] == "2026-10-30"
    assert trace["inputs"][0]["noesis_sha256"] == json.loads(
        next((workspace / "experiments" / "tariffs" / "inputs").iterdir()).read_text())["source"]["noesis_sha256"]
    for mark in trace["marks"]:
        assert mark["value_from_pixels"] == pytest.approx(mark["claim"]["value"], abs=0.01)
        assert mark["claim"]["path"].startswith("deltas.") and mark["claim"]["run_id"] == run["run_id"]
    shifted = svg.replace(f'cy="{trace["marks"][0]["pixel"]["cy"]}"'.encode(), b'cy="1.0"', 1)
    with pytest.raises(ContractError) as caught:
        trace_figure(shifted, {**bundle, "svg_sha256": __import__("hashlib").sha256(shifted).hexdigest()}, run)
    assert caught.value.code == "unverified_derived_figure" and "not where its data puts it" in caught.value.detail


def test_compose_rejects_derived_figures_without_a_verified_converged_run(tmp_path):
    workspace = tmp_path / "workspace"
    proj, claims, series = world(tmp_path, workspace)
    bench = Workbench(workspace, FixtureNoesisSeries(series))
    bench.define_experiment(**{**WORKBENCH_ARGS, "budget": {**WORKBENCH_ARGS["budget"], "max_samples": 200},
                               "convergence": {"min_samples": 200, "tolerance": 0.000001}})
    assert bench.run_sweep("tariffs")["status"] == "partial_convergence"
    with pytest.raises(ContractError) as caught:
        bench.export_figure("tariffs", "retail_price", "essay", "fig-1", "fig-sweep", "Unconverged.")
    assert caught.value.code == "partial_convergence"

    bench.define_experiment(**WORKBENCH_ARGS)
    bench.run_sweep("tariffs")
    bench.export_figure("tariffs", "retail_price", "essay", "fig-1", "fig-sweep", "Converged.")
    assert audit(proj, FixtureNoesis(claims)) == []
    run_copy = next((proj.root / ".compose" / "runs").iterdir())
    data = json.loads(run_copy.read_text())
    data["deltas"]["tariff_25"]["retail_price"]["mean"] += 1.0                 # a doctored run bundle
    run_copy.write_text(json.dumps(data))
    [finding] = audit(proj, FixtureNoesis(claims))
    assert (finding["code"], finding["block_id"]) == ("unverified_derived_figure", "fig-1")
    data["status"] = "partial_convergence"
    run_copy.write_text(json.dumps(data))
    assert audit(proj, FixtureNoesis(claims))[0]["detail"].startswith("partial_convergence")


def test_forecast_bundles_carry_a_horizon_resolution_date_and_proper_scores(tmp_path):
    workspace = tmp_path / "workspace"
    _, _, series = world(tmp_path, workspace)
    bench = Workbench(workspace, FixtureNoesisSeries(series))
    bench.define_experiment(**WORKBENCH_ARGS)
    bench.run_sweep("tariffs")
    run = bench._run("tariffs")
    forecast = forecast_bundle(run, "tariff_25", "retail_price", target="eu/retail-price-index 2027Q2",
                               horizon="2 quarters", resolution_date="2027-08-15", issued="2026-12-18")
    assert forecast["schema"] == "forecast-bundle.v1" and forecast["resolved"] is None
    assert forecast["scoring"]["rules"] == ["pinball", "crps_quantile"] and forecast["run"]["run_id"] == run["run_id"]
    inside = score_forecast(forecast, forecast["quantiles"]["0.5"])
    outside = score_forecast(forecast, forecast["quantiles"]["0.95"] + 10)
    assert inside["covered_90"] and not outside["covered_90"] and inside["crps_quantile"] < outside["crps_quantile"]
