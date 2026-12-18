"""Noesis vintage data connector, units and uncertainty propagation (SIM-02).

**Vintages:** a series is fetched by ``(series_id, as_of)``: the release that was current on that
date, meaning the latest vintage on or before it. The result is snapshotted into a
content-addressed ``noesis-series.v1`` file that an ``experiment.v1`` pins as an input, so
re-running pinned to an earlier ``as_of`` reproduces exactly the same inputs after Noesis ingests a
revision. All snapshots in one input bundle must share one ``as_of`` (``vintage_drift_detected``),
and ``check_drift`` catches a vintage whose content changed after it was snapshotted.

**Units:** every quantity carries a unit. Each currency is its own dimension (``USD``, ``EUR``),
``percent`` and ``ratio`` are distinct dimensionless kinds, and SI-style units compose with ``*``,
``/`` and ``^``. Addition and subtraction need identical units (``unit_mismatch``). Multiplication
and division combine them.

**Uncertainty:** values are ``Uncertain(estimate, ci_low, ci_high, n, method, unit)``, never bare
floats. Sums combine interval half-widths in quadrature, and products combine relative half-widths
(independent errors). ``float()`` on an uncertain value raises ``uncertainty_dropped``, and so does
an observation that arrives without its bounds.
"""

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from techne.contract import ContractError, closed, pretty, sha256_bytes, write_once

SCHEMA = "noesis-series.v1"
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
CURRENCY = re.compile(r"[A-Z]{3}")
BASE = {"kg": ("kg", 1.0), "g": ("kg", 1e-3), "t": ("kg", 1e3), "m": ("m", 1.0), "km": ("m", 1e3), "s": ("s", 1.0),
        "h": ("s", 3600.0), "day": ("s", 86400.0), "person": ("person", 1.0), "count": ("count", 1.0),
        "percent": ("percent", 1.0), "ratio": ("ratio", 1.0), "1": ("", 1.0)}


@dataclass(frozen=True)
class Unit:
    dims: tuple[tuple[str, int], ...]
    scale: float = 1.0
    label: str = ""

    @classmethod
    def parse(cls, text: str) -> "Unit":
        if not isinstance(text, str) or not text.strip():
            raise ContractError("unit_mismatch", "a unit is required")
        dims: dict[str, int] = {}
        scale = 1.0
        for sign, token in re.findall(r"([*/]?)\s*([A-Za-z0-9^]+)", text.replace(" ", "")):
            name, _, power = token.partition("^")
            exponent = int(power or 1) * (-1 if sign == "/" else 1)
            if CURRENCY.fullmatch(name):
                dim, factor = f"currency:{name}", 1.0
            elif name in BASE:
                dim, factor = BASE[name]
            else:
                raise ContractError("unit_mismatch", f"unknown unit {name!r} in {text!r}")
            scale *= factor ** exponent
            if dim:
                dims[dim] = dims.get(dim, 0) + exponent
        return cls(tuple(sorted((d, e) for d, e in dims.items() if e)), scale, text)

    def __mul__(self, other: "Unit") -> "Unit":
        dims = dict(self.dims)
        for d, e in other.dims:
            dims[d] = dims.get(d, 0) + e
        return Unit(tuple(sorted((d, e) for d, e in dims.items() if e)), self.scale * other.scale,
                    f"{self.label}*{other.label}")

    def __truediv__(self, other: "Unit") -> "Unit":
        inverse = Unit(tuple((d, -e) for d, e in other.dims), 1 / other.scale, other.label)
        result = self * inverse
        return Unit(result.dims, result.scale, f"{self.label}/{other.label}")

    def same(self, other: "Unit") -> bool:
        return self.dims == other.dims and math.isclose(self.scale, other.scale)


@dataclass(frozen=True)
class Uncertain:
    estimate: float
    ci_low: float
    ci_high: float
    unit: Unit
    n: int | None = None
    method: str = "reported"

    def __post_init__(self) -> None:
        if not self.ci_low <= self.estimate <= self.ci_high:
            raise ContractError("invalid_series", f"interval [{self.ci_low}, {self.ci_high}] excludes {self.estimate}")

    def __float__(self) -> float:
        raise ContractError("uncertainty_dropped", "use .estimate explicitly; bounds are never dropped silently")

    @property
    def half_width(self) -> float:
        return (self.ci_high - self.ci_low) / 2

    def _additive(self, other: "Uncertain", sign: int) -> "Uncertain":
        if not isinstance(other, Uncertain):
            raise ContractError("uncertainty_dropped", "combine with another Uncertain, not a bare number")
        if not self.unit.same(other.unit):
            raise ContractError("unit_mismatch", f"cannot add {self.unit.label} and {other.unit.label}")
        estimate = self.estimate + sign * other.estimate
        half = math.hypot(self.half_width, other.half_width)
        return Uncertain(estimate, estimate - half, estimate + half, self.unit, None, "quadrature")

    def __add__(self, other: "Uncertain") -> "Uncertain":
        return self._additive(other, 1)

    def __sub__(self, other: "Uncertain") -> "Uncertain":
        return self._additive(other, -1)

    def _multiplicative(self, other: "Uncertain", divide: bool) -> "Uncertain":
        if not isinstance(other, Uncertain):
            raise ContractError("uncertainty_dropped", "combine with another Uncertain, not a bare number")
        estimate = self.estimate / other.estimate if divide else self.estimate * other.estimate
        relative = math.hypot(self.half_width / abs(self.estimate) if self.estimate else 0.0,
                              other.half_width / abs(other.estimate) if other.estimate else 0.0)
        half = abs(estimate) * relative
        unit = self.unit / other.unit if divide else self.unit * other.unit
        return Uncertain(estimate, estimate - half, estimate + half, unit, None, "relative_quadrature")

    def __mul__(self, other: "Uncertain") -> "Uncertain":
        return self._multiplicative(other, False)

    def __truediv__(self, other: "Uncertain") -> "Uncertain":
        return self._multiplicative(other, True)

    def to_dict(self) -> dict[str, Any]:
        return {"estimate": self.estimate, "ci_low": self.ci_low, "ci_high": self.ci_high, "n": self.n,
                "method": self.method, "unit": self.unit.label}


@dataclass(frozen=True)
class Series:
    series_id: str
    vintage: str
    as_of: str
    unit: Unit
    frequency: str
    observations: tuple[tuple[str, Uncertain], ...] = field(default_factory=tuple)

    def value(self, period: str) -> Uncertain:
        for p, v in self.observations:
            if p == period:
                return v
        raise ContractError("period_not_found", f"{self.series_id} {period}")


def parse_series(data: Any, as_of: str | None = None) -> Series:
    closed(data, "invalid_series", "series", {"schema", "series_id", "vintage", "unit", "frequency", "observations"},
           {"as_of", "source"})
    if data["schema"] != SCHEMA or not DATE.fullmatch(str(data["vintage"])):
        raise ContractError("invalid_series", "schema/vintage")
    unit = Unit.parse(data["unit"])
    observations = []
    for row in data["observations"]:
        if not isinstance(row, dict) or "period" not in row or "estimate" not in row:
            raise ContractError("invalid_series", "observation needs period and estimate")
        if "ci_low" not in row or "ci_high" not in row or "method" not in row:
            raise ContractError("uncertainty_dropped", f"{data['series_id']} {row['period']}: bounds or method missing")
        closed(row, "invalid_series", "observation", {"period", "estimate", "ci_low", "ci_high", "method"}, {"n"})
        observations.append((str(row["period"]), Uncertain(float(row["estimate"]), float(row["ci_low"]),
                                                           float(row["ci_high"]), unit, row.get("n"), row["method"])))
    return Series(data["series_id"], data["vintage"], as_of or data.get("as_of", data["vintage"]), unit,
                  data["frequency"], tuple(observations))


class SeriesSource(Protocol):
    def vintages(self, series_id: str) -> list[str]: ...
    def fetch(self, series_id: str, vintage: str) -> bytes: ...


class FixtureNoesisSeries:
    """A directory of ``<series_id>@<vintage>.json`` releases standing in for Noesis's quantitative layer."""

    def __init__(self, root: Path):
        self.root = root

    def vintages(self, series_id: str) -> list[str]:
        return sorted(p.stem.split("@", 1)[1] for p in self.root.glob(f"{series_id.replace('/', '__')}@*.json"))

    def fetch(self, series_id: str, vintage: str) -> bytes:
        return (self.root / f"{series_id.replace('/', '__')}@{vintage}.json").read_bytes()


def resolve_vintage(source: SeriesSource, series_id: str, as_of: str) -> str:
    if not DATE.fullmatch(as_of):
        raise ContractError("invalid_series", "as_of must be YYYY-MM-DD")
    eligible = [v for v in source.vintages(series_id) if v <= as_of]
    if not eligible:
        raise ContractError("vintage_unavailable", f"{series_id} has no release on or before {as_of}")
    return max(eligible)


def snapshot(source: SeriesSource, series_id: str, as_of: str, out: Path) -> dict[str, Any]:
    """Freeze the release current on ``as_of`` into a content-addressed snapshot file."""
    vintage = resolve_vintage(source, series_id, as_of)
    raw = source.fetch(series_id, vintage)
    data = json.loads(raw)
    parse_series(data)  # bounds, units and schema checked before anything is pinned
    frozen = pretty({**data, "as_of": as_of, "source": {"noesis_sha256": sha256_bytes(raw)}})
    digest = sha256_bytes(frozen)
    path = out / f"{digest}.json"
    write_once(path, frozen)
    return {"series_id": series_id, "as_of": as_of, "vintage": vintage, "path": path, "sha256": digest,
            "noesis_sha256": sha256_bytes(raw)}


def build_inputs(source: SeriesSource, requests: list[tuple[str, str, str]], out: Path, *,
                 derive: list[dict[str, Any]] | None = None, allow_mixed_vintages: bool = False) -> list[dict[str, Any]]:
    """Snapshot ``(name, series_id, as_of)`` requests and validate declared derivations pre-run.

    ``derive`` entries are ``{"name", "op": add|sub|mul|div, "args": [a, b]}`` over input names. Their
    unit algebra is checked now, so an impossible combination (say currency + percent) fails before
    any experiment runs.
    """
    as_ofs = {as_of for _, _, as_of in requests}
    if len(as_ofs) > 1 and not allow_mixed_vintages:
        raise ContractError("vintage_drift_detected", f"inputs mix as_of dates {sorted(as_ofs)}")
    entries, units = [], {}
    for name, series_id, as_of in requests:
        frozen = snapshot(source, series_id, as_of, out)
        units[name] = Unit.parse(json.loads(frozen["path"].read_text())["unit"])
        entries.append({"name": name, "path": frozen["path"].name, "sha256": frozen["sha256"],
                        "series_id": series_id, "as_of": as_of, "vintage": frozen["vintage"]})
    for step in derive or []:
        a, b = (units.get(x) for x in step["args"])
        if a is None or b is None:
            raise ContractError("invalid_series", f"derive {step['name']}: unknown input")
        if step["op"] in ("add", "sub"):
            if not a.same(b):
                raise ContractError("unit_mismatch", f"derive {step['name']}: {step['op']} {a.label} and {b.label}")
            units[step["name"]] = a
        elif step["op"] in ("mul", "div"):
            units[step["name"]] = a * b if step["op"] == "mul" else a / b
        else:
            raise ContractError("invalid_series", f"derive {step['name']}: unknown op {step['op']}")
    return entries


def load_snapshot(raw: bytes) -> Series:
    data = json.loads(raw)
    return parse_series({k: v for k, v in data.items() if k != "source"}, data.get("as_of"))


def check_drift(source: SeriesSource, entry: dict[str, Any], root: Path) -> None:
    """Fail if the vintage a snapshot froze now resolves differently or its content changed in Noesis."""
    data = json.loads((root / entry["path"]).read_text())
    vintage = resolve_vintage(source, entry["series_id"], entry["as_of"])
    if vintage != data["vintage"]:
        raise ContractError("vintage_drift_detected", f"{entry['series_id']} as of {entry['as_of']} is now {vintage}")
    if sha256_bytes(source.fetch(entry["series_id"], vintage)) != data["source"]["noesis_sha256"]:
        raise ContractError("vintage_drift_detected", f"{entry['series_id']}@{vintage} was revised in place")
