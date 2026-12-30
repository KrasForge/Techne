"""Hard ceilings for a run (TECHNE-208): input and output tokens, USD, wall-clock time and turns without progress.

The worker's ``[limits]``, a profile's and the process's ``metadata.harness.limits`` combine to the strictest.
Token and cost ceilings are checked before a model request. The transcript only grows, so the next request
costs at least the input of the last one: a request that cannot fit is never sent.
"""

from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from typing import Any


class LimitError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Limits:
    input_tokens: int | None = None
    cost_usd: float | None = None
    wall_seconds: float | None = None
    unproductive_turns: int | None = None
    output_tokens: int | None = None

    @classmethod
    def parse(cls, raw: Any) -> "Limits":
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping) or set(raw) - {f.name for f in fields(cls)}:
            raise LimitError("invalid_limits")
        for name, value in raw.items():
            kinds = (int, float) if name in ("cost_usd", "wall_seconds") else (int,)
            if isinstance(value, bool) or not isinstance(value, kinds) or not 0 < value < float("inf"):
                raise LimitError("invalid_limits")
        return cls(**raw)

    def strictest(self, other: "Limits") -> "Limits":
        def least(name: str) -> Any:
            return min((v for v in (getattr(self, name), getattr(other, name)) if v is not None), default=None)
        return Limits(**{f.name: least(f.name) for f in fields(self)})

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass
class Spent:
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    wall_seconds: float = 0.0
    unproductive_turns: int = 0  # in a row, up to now
    last_input: int = 0
    last_cost: float = 0.0

    def add(self, usage: Mapping[str, int], cost_usd: float) -> None:
        self.last_input = sum(usage.get(k, 0) for k in
                              ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        self.last_cost = cost_usd
        self.input_tokens += self.last_input
        self.output_tokens += usage.get("output_tokens", 0)
        self.cost_usd += cost_usd

    def exceeded(self, limits: Limits) -> str | None:
        """The ceiling that forbids another model request, if one does."""
        if limits.input_tokens is not None and self.input_tokens + self.last_input > limits.input_tokens:
            return "input_tokens"
        if limits.output_tokens is not None and self.output_tokens >= limits.output_tokens:
            return "output_tokens"
        if limits.cost_usd is not None and self.cost_usd >= limits.cost_usd:
            return "cost_usd"
        if limits.wall_seconds is not None and self.wall_seconds >= limits.wall_seconds:
            return "wall_seconds"
        if limits.unproductive_turns is not None and self.unproductive_turns >= limits.unproductive_turns:
            return "unproductive_turns"
        return None

    def nearly(self, limits: Limits, share: float) -> bool:
        """Whether this share of a ceiling that grows with each turn is gone."""
        return any(limit is not None and used >= share * limit for used, limit in (
            (self.input_tokens, limits.input_tokens), (self.output_tokens, limits.output_tokens), (self.cost_usd, limits.cost_usd),
            (self.wall_seconds, limits.wall_seconds)))

    def to_dict(self) -> dict[str, Any]:
        return {"input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                "cost_usd": round(self.cost_usd, 6), "wall_seconds": round(self.wall_seconds, 3),
                "unproductive_turns": self.unproductive_turns}
