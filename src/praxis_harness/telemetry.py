"""Per-turn routing telemetry and offline replay (HARNESS-06).

Each turn is reported to the kernel as a ``worker.usage`` event. Its values carry the budgeted
measures (``tokens``, ``tool_calls``, ``cost_microusd``) and the cache counters. Its ``usage_id``
carries the categorical fields: ``turn-<n>;task=<task_class>;model=<provider/model>;cache=<permille>``.
The same record, plus the cost in USD and the playbook hashes, is appended to
``.praxis/telemetry/<attempt_id>.jsonl`` in the staging Workspace, which Praxis keeps out of
canonical publication. ``contract_approved`` isn't known per turn: replay joins it from the kernel's
verification result, or checks a Praxis ``Contract``'s required outputs against the run's recorded outputs.
"""

import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from praxis.evaluators.protocol import Evaluation
from praxis.kernel.contracts import Contract

TELEMETRY_DIR = ".praxis/telemetry"
SCHEMA = "techne.turn-telemetry"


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
