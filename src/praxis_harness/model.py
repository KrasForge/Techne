"""Provider-neutral model turn interface. Streaming provider adapters arrive with HARNESS-02."""

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments: dict[str, Any]
    signature: str = ""  # opaque, from the provider: Gemini wants it back with the call, unchanged


@dataclass(frozen=True)
class ModelTurn:
    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    usage: dict[str, int] = field(default_factory=dict)
    cut_off: bool = False  # the output limit ended the turn, so text without a tool call is no answer


class Model(Protocol):
    """One assistant turn. Implementations must abort their in-flight request promptly when the
    awaiting task is cancelled: hard cancel depends on it."""

    async def complete(self, system: str, tools: list[dict[str, Any]],
                       messages: list[dict[str, Any]]) -> ModelTurn: ...


class ScriptedModel:
    """Deterministic model for tests and dry runs: returns the given turns in order."""

    def __init__(self, turns: list[ModelTurn]):
        self.turns = list(turns)
        self.calls: list[list[dict[str, Any]]] = []
        self.primed: list[list[dict[str, Any]]] = []

    def prime(self, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]]) -> str:
        self.primed.append(list(messages))
        return ""

    async def complete(self, system: str, tools: list[dict[str, Any]],
                       messages: list[dict[str, Any]]) -> ModelTurn:
        self.calls.append(list(messages))
        if not self.turns:
            return ModelTurn(text="")
        return self.turns.pop(0)
