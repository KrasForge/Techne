"""Counterfactual interventions and parameter sweeps under compute budgets (SIM-03).

A ``sweep.v1`` spec names a pinned model, parameter distributions (``uniform``, ``normal`` or a
fixed value), a sampler (``latin_hypercube`` or ``monte_carlo``), named interventions
(``do(var = value)`` or ``do(var = policy:<name>)``), outcomes, a root seed, a budget
(``max_samples``, ``chunk_size``, ``max_workers``, optional ``max_memory_mb`` and
``chunk_timeout_s``) and a convergence rule.

The design matrix is fixed by the seed over the whole budget. Every sample runs the baseline and
each intervention with the same per-sample seed (common random numbers). Chunks of samples run in
guarded child interpreters (``techne.sim.child``'s guard), with bounded parallelism and memory
caps, and each chunk is persisted write-once.

Convergence is checked at chunk boundaries: the 5%, 50% and 95% delta quantiles must agree between
the first half and all samples within the tolerance. Stopping is therefore deterministic and
reruns are byte-identical.

The result is a ``run-bundle.v1`` of kind ``sweep``. It has delta distributions (mean, quantiles,
a CI of the mean) per intervention and outcome, and first-order sensitivity indices (correlation
ratio over 10 quantile bins) ranking the parameters. Its ``status`` is ``converged`` only when the
loop itself saw convergence. Hitting the sample budget first, or finalizing the chunks of a killed
sweep, gives ``partial_convergence``. ``require_converged`` refuses such a bundle, so no unconverged
tail estimate is ever released as final.

``process_specs`` describes the chunks as Praxis process nodes with wall-clock and memory budgets.
"""

import json
import math
import os
import random
import statistics
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from techne.contract import ContractError, canonical, closed, is_sha256, pretty, require, sha256_bytes, sha256_file, \
    write_once

SCHEMA = "sweep.v1"
CODE = "invalid_sweep"
QUANTILES = (0.05, 0.5, 0.95)


def load_spec(path: Path) -> dict[str, Any]:
    spec = json.loads(path.read_text())
    closed(spec, CODE, "sweep", {"schema", "sweep_id", "model", "parameters", "sampler", "interventions", "outcomes",
                                 "prng", "budget", "convergence"}, {"inputs"})
    require(spec["schema"] == SCHEMA, CODE, f"schema must be {SCHEMA}")
    closed(spec["model"], CODE, "model", {"path", "entrypoint", "sha256"})
    require(is_sha256(spec["model"]["sha256"]), CODE, "model.sha256")
    for name, dist in spec["parameters"].items():
        if isinstance(dist, dict):
            kind = dist.get("dist")
            closed(dist, CODE, f"parameters.{name}", {"dist", "low", "high"} if kind == "uniform" else {"dist", "mean", "sd"})
            require(kind in ("uniform", "normal"), CODE, f"parameters.{name}.dist")
    require(spec["sampler"] in ("latin_hypercube", "monte_carlo"), CODE, "sampler")
    names = set()
    for item in spec["interventions"]:
        closed(item, CODE, "intervention", {"name", "do"})
        require(item["name"] not in names and item["name"] != "baseline" and isinstance(item["do"], dict) and bool(item["do"]),
                CODE, f"intervention {item['name']}")
        names.add(item["name"])
    budget = closed(spec["budget"], CODE, "budget", {"max_samples", "chunk_size"},
                    {"max_workers", "max_memory_mb", "chunk_timeout_s"})
    require(all(type(budget[k]) is int and budget[k] > 0 for k in ("max_samples", "chunk_size")), CODE, "budget")
    closed(spec["convergence"], CODE, "convergence", {"min_samples", "tolerance"})
    closed(spec["prng"], CODE, "prng", {"algorithm", "root_seed"})
    require(spec["prng"]["algorithm"] == "mt19937", CODE, "prng.algorithm")
    model = path.parent / spec["model"]["path"]
    if not model.is_file() or sha256_file(model) != spec["model"]["sha256"]:
        raise ContractError("nondeterministic_experiment_input", "model differs from its pinned sha256")
    for entry in spec.get("inputs", []):  # optional pinned inputs (SIM-02 snapshots), passed to simulate()
        closed(entry, CODE, "inputs[]", {"name", "path", "sha256"})
        target = path.parent / entry["path"]
        require(is_sha256(entry["sha256"]) and ".." not in Path(entry["path"]).parts, CODE, f"inputs.{entry['name']}")
        if not target.is_file() or sha256_file(target) != entry["sha256"]:
            raise ContractError("nondeterministic_experiment_input", f"input {entry['name']} differs from its pin")
    return dict(spec)


def run_id(spec: dict[str, Any]) -> str:
    return "sweep_" + sha256_bytes(canonical(spec))[:32]


def design(spec: dict[str, Any]) -> list[dict[str, float]]:
    """The full sample matrix over the budget: stratified per parameter for Latin hypercube."""
    n = spec["budget"]["max_samples"]
    seed = spec["prng"]["root_seed"]
    columns: dict[str, list[float]] = {}
    for name in sorted(spec["parameters"]):
        dist = spec["parameters"][name]
        if not isinstance(dist, dict):
            columns[name] = [float(dist)] * n
            continue
        rng = random.Random(f"{seed}:{name}")
        if spec["sampler"] == "latin_hypercube":
            strata = list(range(n))
            rng.shuffle(strata)
            units = [(s + rng.random()) / n for s in strata]
        else:
            units = [rng.random() for _ in range(n)]
        if dist["dist"] == "uniform":
            columns[name] = [dist["low"] + u * (dist["high"] - dist["low"]) for u in units]
        else:
            normal = statistics.NormalDist(dist["mean"], dist["sd"])
            columns[name] = [normal.inv_cdf(min(max(u, 1e-12), 1 - 1e-12)) for u in units]
    return [{name: columns[name][i] for name in columns} for i in range(n)]


def sample_seed(spec: dict[str, Any], index: int) -> int:
    return int(sha256_bytes(f"{spec['prng']['root_seed']}:sample:{index}".encode())[:16], 16)


def _quantile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    position = q * (len(ordered) - 1)
    low = math.floor(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def summarize(values: list[float]) -> dict[str, float]:
    mean = statistics.fmean(values)
    sd = statistics.stdev(values) if len(values) > 1 else 0.0
    half = 1.96 * sd / math.sqrt(len(values))
    return {"n": len(values), "mean": mean, "mean_ci_low": mean - half, "mean_ci_high": mean + half,
            **{f"q{int(q * 100):02d}": _quantile(values, q) for q in QUANTILES}}


def first_order(x: list[float], y: list[float], bins: int = 10) -> float:
    """Correlation ratio Var(E[Y|X]) / Var(Y) over quantile bins of X: a first-order index estimate."""
    total = statistics.pvariance(y)
    if total == 0 or len(set(x)) < 2:
        return 0.0
    order = sorted(range(len(x)), key=lambda i: x[i])
    groups = [order[k * len(order) // bins:(k + 1) * len(order) // bins] for k in range(bins)]
    mean = statistics.fmean(y)
    between = sum(len(g) * (statistics.fmean(y[i] for i in g) - mean) ** 2 for g in groups if g) / len(y)
    return max(0.0, min(1.0, between / total))


def _deltas(spec: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, dict[str, list[float]]]:
    return {item["name"]: {o: [r["scenarios"][item["name"]][o] - r["scenarios"]["baseline"][o] for r in rows]
                           for o in spec["outcomes"]} for item in spec["interventions"]}


def converged(spec: dict[str, Any], rows: list[dict[str, Any]]) -> bool:
    if len(rows) < spec["convergence"]["min_samples"]:
        return False
    tolerance = spec["convergence"]["tolerance"]
    half = rows[: len(rows) // 2]
    for name, outcomes in _deltas(spec, rows).items():
        first = _deltas(spec, half)[name]
        for outcome, values in outcomes.items():
            scale = max(abs(_quantile(values, 0.95) - _quantile(values, 0.05)), 1e-12)
            for q in QUANTILES:
                if abs(_quantile(values, q) - _quantile(first[outcome], q)) / scale > tolerance:
                    return False
    return True


def _run_chunk(spec_path: Path, start: int, end: int, timeout: float, memory_mb: int | None) -> list[dict[str, Any]]:
    def limit() -> None:  # pragma: no cover - runs in the child
        if memory_mb:
            import resource
            resource.setrlimit(resource.RLIMIT_AS, (memory_mb << 20, memory_mb << 20))
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8"}
    result = subprocess.run([sys.executable, "-I", "-m", "techne.sim.sweep_child", str(spec_path), str(start), str(end)],
                            capture_output=True, text=True, timeout=timeout, env=env, cwd=spec_path.parent,
                            preexec_fn=limit if memory_mb else None)
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        raise ContractError("experiment_failed", result.stderr[-2000:]) from None
    if "error" in payload:
        raise ContractError(payload["error"], payload.get("detail", ""))
    rows: list[dict[str, Any]] = payload["rows"]
    return rows


def _chunk_files(directory: Path) -> list[Path]:
    return sorted(directory.glob("chunk-*.json"), key=lambda p: int(p.stem.split("-")[1]))


def run_sweep(spec_path: Path, store: Path, *, stop_after_chunks: int | None = None) -> dict[str, Any]:
    """Run chunks until convergence or budget; ``stop_after_chunks`` simulates an operator stop."""
    spec = load_spec(spec_path)
    directory = store / "sweeps" / run_id(spec)
    chunks = directory / "chunks"
    chunks.mkdir(parents=True, exist_ok=True)
    budget = spec["budget"]
    starts = list(range(0, budget["max_samples"], budget["chunk_size"]))
    workers = budget.get("max_workers", 2)
    done_rows: list[dict[str, Any]] = []
    status = "partial_convergence"
    ran = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for wave in range(0, len(starts), workers):
            batch = starts[wave:wave + workers]
            futures = {}
            for start in batch:
                path = chunks / f"chunk-{start}.json"
                if path.exists():
                    continue
                end = min(start + budget["chunk_size"], budget["max_samples"])
                futures[start] = pool.submit(_run_chunk, spec_path, start, end, budget.get("chunk_timeout_s", 300),
                                             budget.get("max_memory_mb"))
            for start, future in sorted(futures.items()):
                write_once(chunks / f"chunk-{start}.json", canonical(future.result()), code="non_reproducible_artifact")
            for start in batch:  # evaluate convergence chunk by chunk, in order: deterministic stopping
                done_rows += json.loads((chunks / f"chunk-{start}.json").read_text())
                ran += 1
                if converged(spec, done_rows):
                    status = "converged"
                    break
                if stop_after_chunks is not None and ran >= stop_after_chunks:
                    break
            if status == "converged" or (stop_after_chunks is not None and ran >= stop_after_chunks):
                break
    return finalize(spec_path, store, status=status, rows=done_rows)


def finalize(spec_path: Path, store: Path, *, status: str = "partial_convergence",
             rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Write the sweep's run bundle. After a crash this is called on the persisted chunks alone, and
    a result the loop never saw converge is ``partial_convergence``."""
    spec = load_spec(spec_path)
    directory = store / "sweeps" / run_id(spec)
    if rows is None:
        rows = []
        for path in _chunk_files(directory / "chunks"):
            rows += json.loads(path.read_text())
    if not rows:
        raise ContractError("partial_convergence", "no completed chunks")
    params = sorted(spec["parameters"])
    deltas = _deltas(spec, rows)
    sensitivity = {}
    for name, outcomes in deltas.items():
        for outcome, values in outcomes.items():
            scores = sorted(((round(first_order([r["params"][p] for r in rows], values), 6), p) for p in params),
                            key=lambda s: (-s[0], s[1]))
            sensitivity[f"{name}:{outcome}"] = [{"parameter": p, "first_order": s} for s, p in scores]
    summary = {name: {o: summarize(v) for o, v in outcomes.items()} for name, outcomes in deltas.items()}
    checksums = {"rows": sha256_bytes(canonical(rows)), "deltas": sha256_bytes(canonical(summary))}
    bundle = {"schema": "run-bundle.v1", "kind": "sweep", "run_id": run_id(spec), "experiment_sha256": sha256_bytes(
              canonical(spec)), "experiment": spec, "status": status, "samples_done": len(rows),
              "sample_budget": spec["budget"]["max_samples"], "deltas": summary, "sensitivity": sensitivity,
              "sensitivity_method": "first-order correlation ratio, 10 quantile bins", "checksums": checksums,
              "summary_sha256": sha256_bytes(canonical(checksums))}
    target = directory / "run-bundle.json"
    if target.exists() and json.loads(target.read_text()).get("status") == "converged" and status != "converged":
        raise ContractError("non_reproducible_artifact", "a converged bundle already exists for this sweep")
    target.write_bytes(pretty(bundle))
    return bundle


def require_converged(bundle: dict[str, Any]) -> None:
    """Downstream release consumers (COMPOSE-02, SIM-04) accept only converged results."""
    if bundle.get("status") != "converged":
        raise ContractError("partial_convergence", f"{bundle.get('run_id')}: {bundle.get('samples_done')} of "
                            f"{bundle.get('sample_budget')} samples, not converged; not releasable")


def process_specs(spec_path: Path) -> list[dict[str, Any]]:
    """Chunks as Praxis process nodes with wall-clock and memory budgets."""
    spec = load_spec(spec_path)
    budget = spec["budget"]
    return [{"objective": f"{spec['sweep_id']} samples {s}..{min(s + budget['chunk_size'], budget['max_samples'])}",
             "executor": "local", "argv": ["python", "-I", "-m", "techne.sim.sweep_child", str(spec_path), str(s),
                                           str(min(s + budget["chunk_size"], budget["max_samples"]))],
             "budget": {"wall_milliseconds": int(budget.get("chunk_timeout_s", 300) * 1000)},
             "metadata": {"sweep_run_id": run_id(spec), "max_memory_mb": budget.get("max_memory_mb")}}
            for s in range(0, budget["max_samples"], budget["chunk_size"])]
