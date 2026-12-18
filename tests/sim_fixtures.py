"""Experiment fixtures for the simulation plane."""

import hashlib
import json

SIR = '''import math


def run(params, rng, inputs):
    """A stochastic SIR epidemic: chain-binomial draws from the seeded rng only."""
    n, beta, gamma = params["population"], params["beta"], params["gamma"]
    i = int(inputs["initial"].decode().strip())
    s, r = n - i, 0
    infected = []
    for _ in range(params["days"]):
        p_infect = 1 - math.exp(-beta * i / n)
        new_i = sum(1 for _ in range(s) if rng.random() < p_infect)
        new_r = sum(1 for _ in range(i) if rng.random() < gamma)
        s, i, r = s - new_i, i + new_i - new_r, r + new_r
        infected.append(i)
    return {"tensors": {"infected": infected}, "summary": {"peak": max(infected), "recovered": r}}


def aggregate(results):
    peaks = [v["summary"]["peak"] for _, v in sorted(results.items())]
    return {"mean_peak": sum(peaks) / len(peaks), "nodes": len(peaks)}
'''


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write_experiment(root, model=SIR, grid=None, seed=20261218, initial="5\n", fixed=None, name="experiment.json"):
    root.mkdir(parents=True, exist_ok=True)
    (root / "model.py").write_text(model)
    (root / "initial.txt").write_text(initial)
    (root / "uv.lock").write_text("# pinned dependency lockfile fixture\n")
    manifest = {"schema": "experiment.v1", "experiment_id": "sir-ports",
                "model": {"path": "model.py", "entrypoint": "run", "aggregate": "aggregate",
                          "sha256": sha(model.encode())},
                "parameters": {"grid": grid or {"beta": [0.3, 0.5], "gamma": [0.1]},
                               "fixed": fixed or {"population": 400, "days": 40}},
                "prng": {"algorithm": "mt19937", "root_seed": seed},
                "dependencies": {"lockfile": "uv.lock", "sha256": sha(b"# pinned dependency lockfile fixture\n")},
                "inputs": [{"name": "initial", "path": "initial.txt", "sha256": sha(initial.encode())}]}
    (root / name).write_text(json.dumps(manifest, indent=2))
    return root / name


def release(root, series_id, vintage, unit, values, frequency="quarterly"):
    """One Noesis release (vintage) of a series: values are (period, estimate, half_width)."""
    root.mkdir(parents=True, exist_ok=True)
    data = {"schema": "noesis-series.v1", "series_id": series_id, "vintage": vintage, "unit": unit,
            "frequency": frequency,
            "observations": [{"period": p, "estimate": e, "ci_low": e - h, "ci_high": e + h, "n": 120,
                              "method": "survey_95ci"} for p, e, h in values]}
    (root / f"{series_id.replace('/', '__')}@{vintage}.json").write_text(json.dumps(data, sort_keys=True))


GROWTH_MODEL = '''from techne.sim.series import load_snapshot


def run(params, rng, inputs):
    imports = load_snapshot(inputs["imports"])
    tariff = load_snapshot(inputs["tariff_revenue"])
    q1, q2 = imports.value("2026Q1"), imports.value("2026Q2")
    change = q2 - q1                                         # same unit: interval propagates in quadrature
    share = tariff.value("2026Q2") / q2                      # EUR / EUR: a ratio with propagated error
    noise = rng.gauss(0, params["noise"])
    return {"tensors": {"change": [change.estimate + noise]},
            "summary": {"change": change.to_dict(), "effective_rate": share.to_dict(),
                        "vintages": [imports.vintage, tariff.vintage]}}
'''


PORT_MODEL = '''import math
import time


def phase_in(params):
    return min(0.3, params["tariff"] + 0.1 * params["pass_through"])


def simulate(params, do, rng):
    """tariff -> import price -> retail price -> demand, with a seeded demand shock."""
    tariff = params["tariff"]
    if "tariff" in do:
        tariff = phase_in(params) if do["tariff"] == ("policy", "phase_in") else do["tariff"]
    DELAY
    retail = 100.0 * (1 + params["pass_through"] * tariff)
    demand = 1000.0 * (retail / 100.0) ** (-params["elasticity"]) * math.exp(rng.gauss(0, 0.02))
    return {"retail_price": retail, "demand": demand}
'''


def write_sweep(root, *, max_samples=1200, chunk_size=100, tolerance=0.05, min_samples=200, delay=0.0, workers=2):
    root.mkdir(parents=True, exist_ok=True)
    model = PORT_MODEL.replace("DELAY", f"time.sleep({delay})" if delay else "pass")
    (root / "model.py").write_text(model)
    spec = {"schema": "sweep.v1", "sweep_id": "port-tariffs", "model": {"path": "model.py", "entrypoint": "simulate",
                                                                         "sha256": sha(model.encode())},
            "parameters": {"tariff": {"dist": "uniform", "low": 0.0, "high": 0.1},
                           "pass_through": {"dist": "uniform", "low": 0.2, "high": 0.8},
                           "elasticity": {"dist": "normal", "mean": 1.2, "sd": 0.3}},
            "sampler": "latin_hypercube",
            "interventions": [{"name": "tariff_25", "do": {"tariff": 0.25}},
                              {"name": "phase_in", "do": {"tariff": "policy:phase_in"}}],
            "outcomes": ["retail_price", "demand"], "prng": {"algorithm": "mt19937", "root_seed": 42},
            "budget": {"max_samples": max_samples, "chunk_size": chunk_size, "max_workers": workers,
                       "max_memory_mb": 1024, "chunk_timeout_s": 120},
            "convergence": {"min_samples": min_samples, "tolerance": tolerance}}
    (root / "sweep.json").write_text(json.dumps(spec, indent=2))
    return root / "sweep.json"


INPUT_MODEL = '''from techne.sim.series import load_snapshot


def phase_in(params):
    return min(0.3, params["tariff"] + 0.1 * params["pass_through"])


def simulate(params, do, rng, inputs):
    """Retail price index from Noesis import prices (EUR, vintage-pinned) and the tariff."""
    base = load_snapshot(inputs["imports"]).value("2026Q2").estimate / 10.0
    tariff = params["tariff"]
    if "tariff" in do:
        tariff = phase_in(params) if do["tariff"] == ("policy", "phase_in") else do["tariff"]
    retail = base * (1 + params["pass_through"] * tariff) * (1 + rng.gauss(0, 0.002))
    return {"retail_price": retail}
'''

WORKBENCH_ARGS = {
    "name": "tariffs", "model_source": INPUT_MODEL, "outcomes": ["retail_price"], "root_seed": 42,
    "parameters": {"tariff": {"dist": "uniform", "low": 0.0, "high": 0.1},
                   "pass_through": {"dist": "uniform", "low": 0.2, "high": 0.8}},
    "interventions": [{"name": "tariff_25", "do": {"tariff": 0.25}},
                      {"name": "phase_in", "do": {"tariff": "policy:phase_in"}}],
    "budget": {"max_samples": 800, "chunk_size": 100, "max_workers": 2, "max_memory_mb": 1024, "chunk_timeout_s": 120},
    "convergence": {"min_samples": 200, "tolerance": 0.05},
    "inputs": [{"name": "imports", "series_id": "eu/imports", "as_of": "2026-11-15"}]}
