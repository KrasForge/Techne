"""Guarded child for one sweep chunk: ``python -I -m techne.sim.sweep_child <spec> <start> <end>``.

For each sample in ``[start, end)`` it runs the baseline and every intervention with the same
per-sample seed (common random numbers). The model is ``simulate(params, do, rng) -> {outcome: float}``.
``do`` maps a variable to a value, or to ``("policy", name)`` for ``policy:<name>`` interventions.
"""

import json
import random
import sys
import types
from pathlib import Path
from typing import Any

from techne.sim.child import NondeterministicInput, guard
from techne.sim.sweep import design, load_spec, sample_seed


def _do(spec: dict[str, Any], scenario: dict[str, Any]) -> dict[str, Any]:
    return {k: ("policy", v.split(":", 1)[1]) if isinstance(v, str) and v.startswith("policy:") else v
            for k, v in scenario.items()}


def main() -> int:
    spec_path, start, end = Path(sys.argv[1]).resolve(), int(sys.argv[2]), int(sys.argv[3])
    spec = load_spec(spec_path)
    samples = design(spec)
    model_path = (spec_path.parent / spec["model"]["path"]).resolve()
    inputs = {i["name"]: (spec_path.parent / i["path"]).read_bytes() for i in spec.get("inputs", [])}
    guard({str(model_path)})
    try:
        module = types.ModuleType("sweep_model")
        exec(compile(model_path.read_bytes(), str(model_path), "exec"), module.__dict__)
        simulate = getattr(module, spec["model"]["entrypoint"])
        scenarios = {"baseline": {}, **{i["name"]: _do(spec, i["do"]) for i in spec["interventions"]}}
        rows = []
        for index in range(start, end):
            outcomes = {}
            for name, do in scenarios.items():
                rng = random.Random(sample_seed(spec, index))
                result = simulate(dict(samples[index]), dict(do), rng, dict(inputs)) if "inputs" in spec else \
                    simulate(dict(samples[index]), dict(do), rng)
                outcomes[name] = {o: float(result[o]) for o in spec["outcomes"]}
            rows.append({"index": index, "params": samples[index], "scenarios": outcomes})
        sys.stdout.write(json.dumps({"rows": rows}, sort_keys=True, separators=(",", ":"), allow_nan=False))
        return 0
    except NondeterministicInput as exc:
        sys.stdout.write(json.dumps({"error": "nondeterministic_experiment_input", "detail": str(exc)}))
        return 3


if __name__ == "__main__":
    sys.exit(main())
