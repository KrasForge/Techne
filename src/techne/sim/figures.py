"""Self-verifying figure and forecast bundles (SIM-04).

**``figure-bundle.v1``** sits next to its SVG as ``<figure>.svg.bundle.json``. It holds:

- the data table: one row per mark, each with the exact run-bundle path its value comes from;
- a Vega-Lite spec over the same rows;
- the declared pixel scales;
- the SVG's digest;
- the embedded sweep or experiment spec, the run id and summary checksum;
- the PRNG root seed and the pinned input snapshots with their Noesis vintages.

The SVG is rendered deterministically. Every mark carries ``data-row``, and its geometry follows
from the scales.

**``trace_figure``** works offline. It reads each mark's pixels back through the scales and
matches them to a data row. It matches the row to the value at its path in the run bundle,
re-verifies that bundle's checksums and convergence, and follows the bundle to the root seed and
the Noesis series vintages and digests. That gives a pixel-to-claim trace. Any break is
``unverified_derived_figure``, the code COMPOSE-02's release gate uses for a ``derived_figure``
block.

**``forecast-bundle.v1``** carries an explicit target, horizon, quantiles, proper scoring rules
(pinball loss and quantile CRPS) and a future resolution date, for Modulo and Noesis to track and
score once the outcome is known.
"""

import json
import re
from pathlib import Path
from typing import Any

from techne.contract import ContractError, canonical, pretty, sha256_bytes, sha256_file

FIGURE = "figure-bundle.v1"
FORECAST = "forecast-bundle.v1"
WIDTH, HEIGHT, LEFT, RIGHT, TOP, BOTTOM = 480, 260, 64, 16, 20, 40
CODE = "unverified_derived_figure"
MARK = re.compile(r'<circle class="mark" data-row="(\d+)" cx="([\d.-]+)" cy="([\d.-]+)" r="4"/>')
WHISKER = re.compile(r'<line class="whisker" data-row="(\d+)" x1="([\d.-]+)" y1="([\d.-]+)" x2="[\d.-]+" y2="([\d.-]+)"[^>]*/>')


def _lookup(bundle: dict[str, Any], path: str) -> float:
    value: Any = bundle
    for part in path.split("."):
        value = value[part]
    return float(value)


def _scales(rows: list[dict[str, Any]]) -> dict[str, Any]:
    low = min(0.0, min(r["low"] for r in rows))
    high = max(0.0, max(r["high"] for r in rows))
    pad = (high - low) * 0.1 or 1.0
    return {"y": {"domain": [round(low - pad, 6), round(high + pad, 6)], "range": [HEIGHT - BOTTOM, TOP]},
            "x": {"domain": [r["label"] for r in rows], "range": [LEFT, WIDTH - RIGHT]}}


def _y(scales: dict[str, Any], value: float) -> float:
    (d0, d1), (r0, r1) = scales["y"]["domain"], scales["y"]["range"]
    return round(float(r0 + (value - d0) * (r1 - r0) / (d1 - d0)), 3)


def _x(scales: dict[str, Any], index: int) -> float:
    r0, r1 = scales["x"]["range"]
    band = (r1 - r0) / len(scales["x"]["domain"])
    return round(float(r0 + band * (index + 0.5)), 3)


def render_svg(rows: list[dict[str, Any]], scales: dict[str, Any], title: str) -> bytes:
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{HEIGHT}" viewBox="0 0 {WIDTH} {HEIGHT}">',
             f'<text x="{LEFT}" y="14" font-size="12" font-family="sans-serif">{title}</text>',
             f'<line x1="{LEFT}" y1="{_y(scales, 0.0)}" x2="{WIDTH - RIGHT}" y2="{_y(scales, 0.0)}" stroke="#999"/>']
    d0, d1 = scales["y"]["domain"]
    for k in range(5):
        tick = d0 + (d1 - d0) * k / 4
        parts.append(f'<text x="{LEFT - 6}" y="{_y(scales, tick) + 4}" font-size="10" text-anchor="end" '
                     f'font-family="sans-serif">{tick:.2f}</text>')
    for index, row in enumerate(rows):
        x = _x(scales, index)
        parts.append(f'<line class="whisker" data-row="{index}" x1="{x}" y1="{_y(scales, row["high"])}" x2="{x}" '
                     f'y2="{_y(scales, row["low"])}" stroke="#4a6fa5" stroke-width="2"/>')
        parts.append(f'<circle class="mark" data-row="{index}" cx="{x}" cy="{_y(scales, row["value"])}" r="4"/>')
        parts.append(f'<text x="{x}" y="{HEIGHT - 16}" font-size="10" text-anchor="middle" font-family="sans-serif">'
                     f'{row["label"]}</text>')
    parts.append("</svg>\n")
    return "".join(parts).encode()


def _inputs(spec: dict[str, Any], root: Path) -> list[dict[str, Any]]:
    traced = []
    for entry in spec.get("inputs", []):
        snapshot = json.loads((root / entry["path"]).read_text())
        traced.append({"name": entry["name"], "sha256": entry["sha256"], "series_id": snapshot.get("series_id"),
                       "vintage": snapshot.get("vintage"), "as_of": snapshot.get("as_of"),
                       "noesis_sha256": snapshot.get("source", {}).get("noesis_sha256")})
    return traced


def figure_from_sweep(run: dict[str, Any], outcome: str, spec_root: Path, svg_path: Path,
                      title: str = "") -> dict[str, Any]:
    """Write ``svg_path`` and its ``.bundle.json`` from a converged sweep: one interval per intervention."""
    from techne.sim.sweep import require_converged

    require_converged(run)
    rows = []
    for name in sorted(run["deltas"]):
        base = f"deltas.{name}.{outcome}"
        rows.append({"label": name, "value": _lookup(run, f"{base}.mean"), "low": _lookup(run, f"{base}.q05"),
                     "high": _lookup(run, f"{base}.q95"),
                     "source": {"value": f"{base}.mean", "low": f"{base}.q05", "high": f"{base}.q95"}})
    scales = _scales(rows)
    svg = render_svg(rows, scales, title or f"Change in {outcome} vs baseline (mean, 5-95%)")
    svg_path.parent.mkdir(parents=True, exist_ok=True)
    svg_path.write_bytes(svg)
    bundle = {"schema": FIGURE, "kind": "interval", "outcome": outcome, "rows": rows, "scales": scales,
              "svg_sha256": sha256_bytes(svg),
              "vega_lite": {"$schema": "https://vega.github.io/schema/vega-lite/v5.json", "data": {"values": [
                  {k: r[k] for k in ("label", "value", "low", "high")} for r in rows]},
                  "layer": [{"mark": "rule", "encoding": {"x": {"field": "label", "type": "nominal"},
                                                          "y": {"field": "low", "type": "quantitative"},
                                                          "y2": {"field": "high"}}},
                            {"mark": "point", "encoding": {"x": {"field": "label", "type": "nominal"},
                                                           "y": {"field": "value", "type": "quantitative"}}}]},
              "experiment": run["experiment"], "experiment_sha256": run["experiment_sha256"],
              "run": {"run_id": run["run_id"], "summary_sha256": run["summary_sha256"], "status": run["status"],
                      "kind": run.get("kind", "experiment")},
              "seed": run["experiment"]["prng"]["root_seed"], "inputs": _inputs(run["experiment"], spec_root)}
    Path(f"{svg_path}.bundle.json").write_bytes(pretty(bundle))
    return bundle


def verify_run(run: dict[str, Any]) -> None:
    from techne.sim.sweep import require_converged

    require_converged(run)
    if sha256_bytes(canonical(run["checksums"])) != run["summary_sha256"]:
        raise ContractError(CODE, "run bundle summary checksum differs")
    if sha256_bytes(canonical(run["experiment"])) != run["experiment_sha256"]:
        raise ContractError(CODE, "run bundle experiment digest differs")
    if run.get("kind") == "sweep" and sha256_bytes(canonical(run["deltas"])) != run["checksums"]["deltas"]:
        raise ContractError(CODE, "sweep deltas differ from their checksum")


def trace_figure(svg: bytes, bundle: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
    """Offline pixel-to-claim trace. Raises ``unverified_derived_figure`` on any break."""
    try:
        if bundle.get("schema") != FIGURE or sha256_bytes(svg) != bundle["svg_sha256"]:
            raise ContractError(CODE, "SVG differs from its figure bundle")
        verify_run(run)
        if run["run_id"] != bundle["run"]["run_id"] or run["experiment_sha256"] != bundle["experiment_sha256"]:
            raise ContractError(CODE, "figure names another run")
        if run["summary_sha256"] != bundle["run"]["summary_sha256"]:
            raise ContractError(CODE, "run summary differs")
        text = svg.decode()
        marks = {int(m[0]): (float(m[1]), float(m[2])) for m in MARK.findall(text)}
        whiskers = {int(m[0]): (float(m[2]), float(m[3])) for m in WHISKER.findall(text)}
        if set(marks) != set(range(len(bundle["rows"]))) or set(whiskers) != set(marks):
            raise ContractError(CODE, "marks and data rows don't correspond")
        traced = []
        for index, row in enumerate(bundle["rows"]):
            for field in ("value", "low", "high"):
                if _lookup(run, row["source"][field]) != row[field]:
                    raise ContractError(CODE, f"row {index} {field} differs from {row['source'][field]}")
            scales = bundle["scales"]
            cx, cy = marks[index]
            y_high, y_low = whiskers[index]
            if (abs(cx - _x(scales, index)) > 0.001 or abs(cy - _y(scales, row["value"])) > 0.001
                    or abs(y_high - _y(scales, row["high"])) > 0.001 or abs(y_low - _y(scales, row["low"])) > 0.001):
                raise ContractError(CODE, f"mark {index} is not where its data puts it")
            (d0, d1), (r0, r1) = scales["y"]["domain"], scales["y"]["range"]
            read_back = d0 + (cy - r0) * (d1 - d0) / (r1 - r0)
            traced.append({"row": index, "label": row["label"], "pixel": {"cx": cx, "cy": cy},
                           "value_from_pixels": round(read_back, 4), "claim": {"run_id": run["run_id"],
                                                                              "path": row["source"]["value"],
                                                                              "value": row["value"]}})
        return {"verified": True, "marks": traced, "run_id": run["run_id"], "seed": run["experiment"]["prng"]["root_seed"],
                "inputs": bundle["inputs"], "status": run["status"]}
    except (KeyError, ValueError, TypeError) as exc:
        if isinstance(exc, ContractError):
            raise
        raise ContractError(CODE, f"{type(exc).__name__}: {exc}") from None


def verify_inputs(bundle: dict[str, Any], spec_root: Path) -> None:
    """The traced input snapshots still exist with their pinned digests (optional, needs the files)."""
    for entry in bundle["inputs"]:
        path = next((spec_root / i["path"] for i in bundle["experiment"].get("inputs", []) if i["name"] == entry["name"]),
                    None)
        if path is None or sha256_file(path) != entry["sha256"]:
            raise ContractError(CODE, f"input {entry['name']} differs from the traced snapshot")


def forecast_bundle(run: dict[str, Any], intervention: str, outcome: str, *, target: str, horizon: str,
                    resolution_date: str, issued: str) -> dict[str, Any]:
    from techne.sim.sweep import require_converged

    require_converged(run)
    stats = run["deltas"][intervention][outcome]
    return {"schema": FORECAST, "target": target, "quantity": f"delta {outcome} under {intervention}",
            "horizon": horizon, "issued": issued, "resolution_date": resolution_date,
            "quantiles": {"0.05": stats["q05"], "0.5": stats["q50"], "0.95": stats["q95"]}, "mean": stats["mean"],
            "scoring": {"rules": ["pinball", "crps_quantile"], "interval_coverage": [0.05, 0.95]},
            "run": {"run_id": run["run_id"], "summary_sha256": run["summary_sha256"]}, "resolved": None}


def score_forecast(forecast: dict[str, Any], actual: float) -> dict[str, Any]:
    """Proper scores once resolved: pinball loss per quantile and their CRPS approximation."""
    losses = {}
    for q_text, value in forecast["quantiles"].items():
        q = float(q_text)
        losses[q_text] = max(q * (actual - value), (q - 1) * (actual - value))
    low, high = forecast["quantiles"]["0.05"], forecast["quantiles"]["0.95"]
    return {"actual": actual, "pinball": losses, "crps_quantile": 2 * sum(losses.values()) / len(losses),
            "covered_90": low <= actual <= high}
