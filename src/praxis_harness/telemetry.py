"""Per-turn routing telemetry, offline replay and Krisis eval export (HARNESS-06, TECHNE-210).

Each turn is reported to the kernel as a ``worker.usage`` event. Its values carry the budgeted
measures (``tokens``, ``tool_calls``, ``cost_microusd``) and the cache counters. Its ``usage_id``
carries the categorical fields: ``turn-<n>;task=<task_class>;model=<provider/model>;cache=<permille>``.
The same record, plus the cost in USD and the playbook hashes, is appended to
``.praxis/telemetry/<attempt_id>.jsonl`` in the staging Workspace, which Praxis keeps out of
canonical publication. ``contract_approved`` isn't known per turn: replay joins it from the kernel's
verification result, or checks a Praxis ``Contract``'s required outputs against the run's recorded outputs.

Offline rankings can be exported either as a Praxis ``Evaluation`` (``evaluation()``) or as a closed,
deterministic ``krisis.eval-v1`` envelope (``krisis_evaluation()``, see ``schemas/krisis.eval-v1.json``)
carrying per-candidate ROI (``cost_usd_per_verified_commit``), prompt-cache target checks, and the
embedded Praxis evaluation payload.
"""

import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from praxis.evaluators.protocol import Evaluation
from praxis.kernel.contracts import Contract

TELEMETRY_DIR = ".praxis/telemetry"
SCHEMA = "techne.turn-telemetry"
KRISIS_SCHEMA = "krisis.eval-v1"
KRISIS_SCHEMA_VERSION = 1
DEFAULT_CACHE_HIT_TARGET = 0.85
RANKING_POLICY = "approval_rate_desc,mean_cost_usd_asc,mean_cache_hit_ratio_desc"


@dataclass(frozen=True)
class TurnTelemetry:
    process_id: str
    attempt_id: str
    turn: int
    task_class: str
    model: str
    cache_hit_ratio: float
    cost_usd: float
    usage: dict[str, int]
    playbooks: tuple[str, ...] = ()
    contract_approved: bool | None = None
    final: bool = False
    outputs: tuple[str, ...] = field(default_factory=tuple)

    @property
    def usage_id(self) -> str:
        return encode_usage_id(self.turn, self.task_class, self.model, self.cache_hit_ratio)

    def to_json(self) -> str:
        data = asdict(self)
        data.update({"schema": SCHEMA, "schema_version": 1, "playbooks": list(self.playbooks),
                     "outputs": list(self.outputs)})
        return json.dumps(data, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> "TurnTelemetry":
        data = json.loads(raw)
        if data.pop("schema", None) != SCHEMA or data.pop("schema_version", None) != 1:
            raise ValueError("not_turn_telemetry")
        data["playbooks"] = tuple(data["playbooks"])
        data["outputs"] = tuple(data["outputs"])
        return cls(**data)


def cache_hit_ratio(usage: Mapping[str, int]) -> float:
    cached = usage.get("cache_read_input_tokens", 0)
    prompt = usage.get("input_tokens", 0) + cached + usage.get("cache_creation_input_tokens", 0)
    return cached / prompt if prompt else 0.0


def encode_usage_id(turn: int, task_class: str, model: str, ratio: float) -> str:
    clean = [str(v).replace(";", "_").replace("=", "_")[:80] for v in (task_class, model)]
    return f"turn-{turn};task={clean[0]};model={clean[1]};cache={round(ratio * 1000)}"


def parse_usage_id(usage_id: str) -> dict[str, Any]:
    """Inverse of ``encode_usage_id``. Accepts the ``<execution id>:`` prefix Praxis's ``RemoteExecutor``
    adds on the kernel side. A plain ``turn-<n>`` id (no routing) parses to the turn only."""
    head, *pairs = usage_id.split(";")
    head = head.rsplit(":", 1)[-1]
    if not head.startswith("turn-") or not head[5:].isdigit():
        raise ValueError("not_turn_usage")
    parsed: dict[str, Any] = {"turn": int(head[5:])}
    for pair in pairs:
        key, _, value = pair.partition("=")
        parsed[key] = int(value) / 1000 if key == "cache" else value
    return parsed


def from_usage_events(events: Iterable[Mapping[str, Any]]) -> list[TurnTelemetry]:
    """Rebuild telemetry from kernel-side ``worker.usage`` event bodies (``{process_id, attempt_id, data}``)."""
    records = []
    for event in events:
        data = event["data"]
        parsed = parse_usage_id(data["usage_id"])
        values = dict(data["values"])
        records.append(TurnTelemetry(event["process_id"], event["attempt_id"], parsed["turn"],
                                     parsed.get("task", ""), parsed.get("model", ""), parsed.get("cache", 0.0),
                                     values.get("cost_microusd", 0) / 1_000_000, values))
    return records


@dataclass(frozen=True)
class Score:
    key: str
    runs: int
    approved: int
    approval_rate: float
    mean_cost_usd: float
    mean_cache_hit_ratio: float


def replay(records: Iterable[TurnTelemetry], *, contract: Contract | None = None,
           verdicts: Mapping[str, bool] | None = None, by: str = "model") -> list[Score]:
    """Rank models (``by="model"``) or model+playbook pairs (``by="pair"``) from logged telemetry.

    A run's approval comes from ``verdicts[process_id]`` (the kernel's verification) when present,
    else from the record's own ``contract_approved``, else from ``contract``'s required outputs
    against the outputs the final turn recorded. A run with no verdict at all counts as not approved.
    Ranking: approval rate, then lower mean cost, then higher cache-hit ratio. Fully offline.
    """
    runs: dict[str, list[TurnTelemetry]] = {}
    for record in records:
        runs.setdefault(record.process_id, []).append(record)
    groups: dict[str, list[tuple[bool, float, float]]] = {}
    for process_id, turns in runs.items():
        turns.sort(key=lambda r: (r.attempt_id, r.turn))
        final = next((t for t in reversed(turns) if t.final), turns[-1])
        if verdicts is not None and process_id in verdicts:
            approved = verdicts[process_id]
        elif final.contract_approved is not None:
            approved = final.contract_approved
        elif contract is not None and final.final:
            approved = set(contract.required_outputs) <= set(final.outputs)
        else:
            approved = False
        key = final.model if by == "model" else f"{final.model}+{','.join(final.playbooks) or '-'}"
        prompt = sum(t.usage.get("input_tokens", 0) + t.usage.get("cache_read_input_tokens", 0)
                     + t.usage.get("cache_creation_input_tokens", 0) for t in turns)
        cached = sum(t.usage.get("cache_read_input_tokens", 0) for t in turns)
        groups.setdefault(key, []).append((approved, sum(t.cost_usd for t in turns), cached / prompt if prompt else 0.0))
    scores = [Score(key, len(items), sum(a for a, _, _ in items), sum(a for a, _, _ in items) / len(items),
                    sum(c for _, c, _ in items) / len(items), sum(r for _, _, r in items) / len(items))
              for key, items in groups.items()]
    return sorted(scores, key=lambda s: (-s.approval_rate, s.mean_cost_usd, -s.mean_cache_hit_ratio, s.key))


def evaluation(scores: list[Score], evaluator_id: str = "techne-routing-replay") -> Evaluation:
    """A Praxis ``Evaluation`` for ``evaluators/``: score is approval rate, ties broken by cost."""
    return Evaluation(evaluator_id, "ok", scores=tuple((s.key, round(s.approval_rate, 6)) for s in scores),
                      comparisons=tuple((a.key, b.key, 1) for a, b in zip(scores, scores[1:])),
                      rationale="approval rate, then mean cost, then cache-hit ratio")


def krisis_evaluation(scores: Iterable[Score], *, evaluator_id: str = "techne-routing-replay",
                      by: str = "model", cache_hit_target: float = DEFAULT_CACHE_HIT_TARGET) -> dict[str, Any]:
    """Build a closed, deterministic ``krisis.eval-v1`` envelope from ranked replay scores.

    Includes per-candidate ROI (``cost_usd_per_verified_commit``), prompt-cache hit-ratio target checks,
    aggregate totals, and the embedded Praxis ``Evaluation`` fields. Fully offline.
    """
    if not isinstance(evaluator_id, str) or not evaluator_id.strip():
        raise ValueError("invalid_evaluator_id")
    if by not in ("model", "pair"):
        raise ValueError("invalid_group_by")
    if not isinstance(cache_hit_target, (int, float)) or isinstance(cache_hit_target, bool) \
            or not math.isfinite(cache_hit_target) or not 0.0 <= float(cache_hit_target) <= 1.0:
        raise ValueError("invalid_cache_hit_target")
    target = float(cache_hit_target)
    ordered = list(scores)
    verdict = evaluation(ordered, evaluator_id=evaluator_id)
    entries: list[dict[str, Any]] = []
    total_runs = 0
    approved_runs = 0
    total_cost = 0.0
    weighted_cache = 0.0
    for rank, item in enumerate(ordered, 1):
        entry_cost = item.mean_cost_usd * item.runs
        total_runs += item.runs
        approved_runs += item.approved
        total_cost += entry_cost
        weighted_cache += item.mean_cache_hit_ratio * item.runs
        entries.append({
            "rank": rank,
            "key": item.key,
            "runs": item.runs,
            "approved": item.approved,
            "approval_rate": round(item.approval_rate, 6),
            "mean_cost_usd": round(item.mean_cost_usd, 6),
            "total_cost_usd": round(entry_cost, 6),
            "cost_usd_per_verified_commit": round(entry_cost / item.approved, 6) if item.approved else None,
            "mean_cache_hit_ratio": round(item.mean_cache_hit_ratio, 6),
            "cache_target_met": item.mean_cache_hit_ratio >= target,
        })
    mean_cache = round(weighted_cache / total_runs, 6) if total_runs else 0.0
    return {
        "schema": KRISIS_SCHEMA,
        "schema_version": KRISIS_SCHEMA_VERSION,
        "evaluator_id": evaluator_id,
        "group_by": by,
        "ranking_policy": RANKING_POLICY,
        "cache_hit_target": round(target, 6),
        "summary": {
            "candidates": len(entries),
            "total_runs": total_runs,
            "approved_runs": approved_runs,
            "overall_approval_rate": round(approved_runs / total_runs, 6) if total_runs else 0.0,
            "total_cost_usd": round(total_cost, 6),
            "cost_usd_per_verified_commit": round(total_cost / approved_runs, 6) if approved_runs else None,
            "mean_cache_hit_ratio": mean_cache,
            "cache_target_met": bool(total_runs and mean_cache >= target),
        },
        "praxis_evaluation": {
            "evaluator_id": verdict.evaluator_id,
            "status": verdict.status,
            "scores": [[key, value] for key, value in verdict.scores],
            "comparisons": [[left, right, outcome] for left, right, outcome in verdict.comparisons],
            "rationale": verdict.rationale,
        },
        "entries": entries,
    }


def krisis_to_json(report: Mapping[str, Any]) -> str:
    """Serialize a ``krisis.eval-v1`` report in canonical deterministic JSON."""
    return json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def parse_krisis_evaluation(raw: str) -> dict[str, Any]:
    """Parse and header-check a ``krisis.eval-v1`` JSON payload."""
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("schema") != KRISIS_SCHEMA \
            or data.get("schema_version") != KRISIS_SCHEMA_VERSION:
        raise ValueError("not_krisis_evaluation")
    return data
