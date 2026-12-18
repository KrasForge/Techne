"""SIM-02: Noesis vintage data connector and uncertainty propagation."""

import json

import pytest

from techne.contract import ContractError
from techne.sim.kernel import run
from techne.sim.series import FixtureNoesisSeries, Uncertain, Unit, build_inputs, check_drift, load_snapshot, parse_series

from sim_fixtures import GROWTH_MODEL, release, sha


def noesis(tmp_path):
    root = tmp_path / "noesis"
    release(root, "eu/imports", "2026-10-30", "EUR", [("2026Q1", 1000.0, 20.0), ("2026Q2", 1080.0, 25.0)])
    release(root, "eu/tariff-revenue", "2026-10-30", "EUR", [("2026Q2", 54.0, 3.0)])
    release(root, "eu/inflation", "2026-10-30", "percent", [("2026Q2", 2.4, 0.2)])
    return root


def test_currency_plus_percentage_fails_pre_run_validation(tmp_path):
    source = FixtureNoesisSeries(noesis(tmp_path))
    with pytest.raises(ContractError) as caught:
        build_inputs(source, [("imports", "eu/imports", "2026-11-15"), ("inflation", "eu/inflation", "2026-11-15")],
                     tmp_path / "inputs", derive=[{"name": "bad", "op": "add", "args": ["imports", "inflation"]}])
    assert caught.value.code == "unit_mismatch" and "EUR and percent" in caught.value.detail
    eur = Uncertain(10.0, 9.0, 11.0, Unit.parse("EUR"))
    pct = Uncertain(2.0, 1.8, 2.2, Unit.parse("percent"))
    usd = Uncertain(10.0, 9.0, 11.0, Unit.parse("USD"))
    for a, b in ((eur, pct), (eur, usd)):
        with pytest.raises(ContractError) as caught:
            a + b
        assert caught.value.code == "unit_mismatch"
    total = eur + Uncertain(5.0, 4.0, 6.0, Unit.parse("EUR"))
    assert (total.estimate, round(total.half_width, 6)) == (15.0, round(2 ** 0.5, 6)) and total.method == "quadrature"
    rate = Uncertain(20.0, 19.0, 21.0, Unit.parse("EUR/person")) * Uncertain(3.0, 2.7, 3.3, Unit.parse("person"))
    assert rate.unit.same(Unit.parse("EUR")) and rate.estimate == 60.0
    assert Unit.parse("km/h").same(Unit.parse("m/s")) is False and Unit.parse("t").scale == 1000.0
    with pytest.raises(ContractError) as caught:
        float(eur)
    assert caught.value.code == "uncertainty_dropped"


def test_observations_without_bounds_are_never_silently_accepted(tmp_path):
    data = {"schema": "noesis-series.v1", "series_id": "x", "vintage": "2026-01-01", "unit": "EUR", "frequency": "annual",
            "observations": [{"period": "2025", "estimate": 1.0}]}
    with pytest.raises(ContractError) as caught:
        parse_series(data)
    assert caught.value.code == "uncertainty_dropped"


def experiment(root, entries):
    root.mkdir(parents=True, exist_ok=True)
    (root / "model.py").write_text(GROWTH_MODEL)
    manifest = {"schema": "experiment.v1", "experiment_id": "tariff-pass-through",
                "model": {"path": "model.py", "entrypoint": "run", "sha256": sha(GROWTH_MODEL.encode())},
                "parameters": {"grid": {"noise": [0.0, 1.0]}}, "prng": {"algorithm": "mt19937", "root_seed": 7},
                "inputs": [{"name": e["name"], "path": f"inputs/{e['path']}", "sha256": e["sha256"]} for e in entries]}
    (root / "experiment.json").write_text(json.dumps(manifest, indent=2))
    return root / "experiment.json"


def test_an_experiment_pinned_to_an_earlier_vintage_is_identical_after_a_revision(tmp_path):
    root = noesis(tmp_path)
    source = FixtureNoesisSeries(root)
    requests = [("imports", "eu/imports", "2026-11-15"), ("tariff_revenue", "eu/tariff-revenue", "2026-11-15")]
    first_inputs = build_inputs(source, requests, tmp_path / "a" / "inputs")
    first = run(experiment(tmp_path / "a", first_inputs), tmp_path / "store")
    summary = first["outputs"][first["nodes"][0]["node_id"]]["summary"]
    assert summary["vintages"] == ["2026-10-30", "2026-10-30"] and summary["change"]["estimate"] == 80.0
    assert summary["change"]["ci_high"] - summary["change"]["estimate"] == pytest.approx((20 ** 2 + 25 ** 2) ** 0.5)
    assert summary["effective_rate"]["unit"] == "EUR/EUR"

    # Noesis ingests a statistical revision (new vintage) after the run.
    release(root, "eu/imports", "2026-11-28", "EUR", [("2026Q1", 1000.0, 20.0), ("2026Q2", 1120.0, 22.0)])
    again_inputs = build_inputs(source, requests, tmp_path / "b" / "inputs")
    assert [e["sha256"] for e in again_inputs] == [e["sha256"] for e in first_inputs]          # identical inputs
    again = run(experiment(tmp_path / "b", again_inputs), tmp_path / "store")
    assert again["run_id"] == first["run_id"] and again["summary_sha256"] == first["summary_sha256"]
    for entry in again_inputs:
        check_drift(source, {**entry, "path": entry["path"]}, tmp_path / "b" / "inputs")
    later = build_inputs(source, [("imports", "eu/imports", "2026-12-01")], tmp_path / "c" / "inputs")
    assert later[0]["vintage"] == "2026-11-28" and later[0]["sha256"] != first_inputs[0]["sha256"]
    assert load_snapshot((tmp_path / "c" / "inputs" / later[0]["path"]).read_bytes()).value("2026Q2").estimate == 1120.0


def test_mixed_or_revised_in_place_vintages_are_drift(tmp_path):
    root = noesis(tmp_path)
    source = FixtureNoesisSeries(root)
    with pytest.raises(ContractError) as caught:
        build_inputs(source, [("imports", "eu/imports", "2026-11-15"), ("t", "eu/tariff-revenue", "2026-12-01")],
                     tmp_path / "inputs")
    assert caught.value.code == "vintage_drift_detected"
    [entry] = build_inputs(source, [("imports", "eu/imports", "2026-11-15")], tmp_path / "inputs")
    release(root, "eu/imports", "2026-10-30", "EUR", [("2026Q1", 990.0, 20.0), ("2026Q2", 1080.0, 25.0)])  # silent edit
    with pytest.raises(ContractError) as caught:
        check_drift(source, entry, tmp_path / "inputs")
    assert caught.value.code == "vintage_drift_detected" and "revised in place" in caught.value.detail
