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
