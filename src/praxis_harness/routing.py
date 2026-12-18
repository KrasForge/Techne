"""Task-profile model routing (HARNESS-06).

``[routing.<task_class>]`` lists ``models`` in preference order and optionally cheaper
``subagent_models`` for delegated child processes. Routing applies when a process names
``metadata.harness.task_class`` and no explicit ``metadata.harness.model``. A route is chosen only
when its provider is configured on this worker and granted to the process: an ``executor`` grant
with action ``execute`` and scope ``provider:<name>`` or ``*``. Otherwise it fails closed with
``provider_not_granted``.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from praxis.executors.protocol import ExecutionRequest

from praxis_harness.authority import GrantView


class RoutingError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Route:
    models: tuple[str, ...]
    subagent_models: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for label in self.models + self.subagent_models:
            if not isinstance(label, str) or "/" not in label or not label.split("/", 1)[1]:
                raise ValueError(f"route model must be '<provider>/<model id>': {label!r}")
        if not self.models:
            raise ValueError("route needs at least one model")


@dataclass(frozen=True)
class Price:
    """USD per million tokens."""

    input: float = 0.0
    output: float = 0.0
    cache_read: float = 0.0
    cache_write: float = 0.0

    def cost_usd(self, usage: Mapping[str, int]) -> float:
        return (usage.get("input_tokens", 0) * self.input + usage.get("output_tokens", 0) * self.output
                + usage.get("cache_read_input_tokens", 0) * self.cache_read
                + usage.get("cache_creation_input_tokens", 0) * self.cache_write) / 1_000_000


def harness_options(request: ExecutionRequest) -> dict[str, Any]:
    options = request.spec.metadata.get("harness", {})
    return options if isinstance(options, dict) else {}


class RouteTable:
    def __init__(self, routes: Mapping[str, Route]):
        self.routes = dict(routes)

    def applies(self, request: ExecutionRequest) -> bool:
        options = harness_options(request)
        return "model" not in options and options.get("task_class") in self.routes

    def select(self, request: ExecutionRequest, providers: Collection[str]) -> str:
        """The first configured, granted model for the process's task class and tier."""
        route = self.routes.get(harness_options(request).get("task_class"))  # type: ignore[arg-type]
        if route is None:
            raise RoutingError("no_route")
        try:
            grants = GrantView.from_json(request.authority_json)
        except ValueError:
            raise RoutingError("invalid_authority_view") from None
        tier = route.subagent_models if request.parent_id is not None and route.subagent_models else route.models
        for label in tier:
            provider = label.split("/", 1)[0]
            if provider in providers and grants.allows_provider(provider):
                return label
        raise RoutingError("provider_not_granted")
