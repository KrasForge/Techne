"""SIM-03: counterfactual interventions and the parameter-sweep engine."""

import os
import signal
import subprocess
import sys
import time

import pytest

from techne.contract import ContractError
from techne.sim.sweep import finalize, process_specs, require_converged, run_id, load_spec, run_sweep

from sim_fixtures import write_sweep


def test_baseline_vs_two_interventions_gives_reproducible_deltas_and_sensitivity_rankings(tmp_path):
    spec = write_sweep(tmp_path / "s")
    first = run_sweep(spec, tmp_path / "store-a")
    second = run_sweep(spec, tmp_path / "store-b")
    assert first == second and first["status"] == "converged"
    assert first["samples_done"] < first["sample_budget"]                 # stopped when converged
    retail = first["deltas"]["tariff_25"]["retail_price"]
    assert retail["q05"] > 0 and retail["mean_ci_low"] <= retail["mean"] <= retail["mean_ci_high"]
    assert first["deltas"]["tariff_25"]["demand"]["q95"] < 0                # a tariff hike always cuts demand
    phase = first["deltas"]["phase_in"]["retail_price"]
    assert 0 < phase["mean"] < retail["mean"]                              # the phased policy bites less
    ranking = [r["parameter"] for r in first["sensitivity"]["tariff_25:retail_price"]]
    assert ranking[0] == "pass_through" and first["sensitivity"]["tariff_25:retail_price"][-1]["first_order"] < 0.05
    demand = {r["parameter"]: r["first_order"] for r in first["sensitivity"]["tariff_25:demand"]}
    assert demand["elasticity"] > 0.1
    nodes = process_specs(spec)
    assert len(nodes) == 12 and nodes[0]["budget"] == {"wall_milliseconds": 120000}


def test_hitting_the_budget_before_convergence_is_partial_and_not_releasable(tmp_path):
    spec = write_sweep(tmp_path / "s", max_samples=200, chunk_size=50, tolerance=0.0001, min_samples=100)
    bundle = run_sweep(spec, tmp_path / "store")
    assert bundle["status"] == "partial_convergence" and bundle["samples_done"] == 200
    with pytest.raises(ContractError) as caught:
        require_converged(bundle)
    assert caught.value.code == "partial_convergence"


def test_killing_a_sweep_at_half_budget_marks_it_partial(tmp_path):
    spec = write_sweep(tmp_path / "s", max_samples=400, chunk_size=20, tolerance=0.0001, min_samples=400,
                       delay=0.005, workers=1)
    store = tmp_path / "store"
    chunks = store / "sweeps" / run_id(load_spec(spec)) / "chunks"
    child = subprocess.Popen([sys.executable, "-m", "techne.cli", "sim", "sweep", str(spec), "--store", str(store)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 120
    while (not chunks.exists() or len(list(chunks.glob("chunk-*.json"))) < 10) and time.monotonic() < deadline:
        time.sleep(0.02)
    os.kill(child.pid, signal.SIGKILL)                                     # 50% of the sample budget
    child.wait()
    bundle = finalize(spec, store)
    assert bundle["status"] == "partial_convergence" and 200 <= bundle["samples_done"] < 400
    with pytest.raises(ContractError) as caught:
        require_converged(bundle)
    assert "not releasable" in caught.value.detail
    resumed = run_sweep(spec, store, stop_after_chunks=20)                 # resumes from persisted chunks
    assert resumed["samples_done"] == 400
