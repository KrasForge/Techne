"""Build a provider model for a process from worker configuration and ``metadata.harness.model``."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from praxis.executors.protocol import ExecutionRequest

from praxis_harness.model import Model
from praxis_harness.providers.anthropic import AnthropicModel
from praxis_harness.providers.gemini import GeminiModel
from praxis_harness.providers.login import PROGRAMS, LoginModel
from praxis_harness.providers.openai_chat import OpenAIChatModel
from praxis_harness.routing import RouteTable, RoutingError

KINDS = {"anthropic", "openai_chat", "gemini", *PROGRAMS}


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    kind: str
    api_key: str | None = None
    base_url: str | None = None
    max_tokens: int = 4096
    max_tokens_field: str | None = None
    login: str | None = None  # antigravity: the home directory in which it was signed in
    program: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"unknown provider kind: {self.kind}")
        if self.kind not in PROGRAMS and (self.login or self.program):
            raise ValueError(f"provider {self.name}: login and program are for {' and '.join(PROGRAMS)}")
        if self.kind == "antigravity":
            if not self.login or self.api_key:
                raise ValueError(f"provider {self.name} needs login, the directory in which Antigravity was signed in, and no key")
        elif self.kind != "openai_chat" and not self.api_key:
            raise ValueError(f"provider {self.name} needs an API key")

    def build(self, model: str) -> Model:
        built = self._build(model)
        built.label = f"{self.name}/{model}"  # type: ignore[attr-defined]
        return built

    def _build(self, model: str) -> Model:
        if self.kind in PROGRAMS:
            return LoginModel(self.kind, model, token=self.api_key, login=self.login, program=self.program)
        extra: dict[str, Any] = {"max_tokens": self.max_tokens}
        if self.base_url:
            extra["base_url"] = self.base_url
        if self.kind == "anthropic":
            assert self.api_key is not None
            return AnthropicModel(model, self.api_key, **extra)
        if self.kind == "gemini":
            assert self.api_key is not None
            return GeminiModel(model, self.api_key, **extra)
        if self.max_tokens_field:
            extra["max_tokens_field"] = self.max_tokens_field
        return OpenAIChatModel(model, self.api_key, **extra)


def model_factory(providers: Mapping[str, ProviderConfig], default_model: str | None,
                  routes: RouteTable | None = None) -> Callable[[ExecutionRequest], Model | None]:
    """``metadata.harness.model`` (or the worker default) is ``"<provider>/<model id>"``. With a
    ``metadata.harness.task_class`` that has a route and no explicit model, the route decides
    (HARNESS-06); it raises ``RoutingError`` rather than fall back to an ungranted provider."""

    def model_for(request: ExecutionRequest) -> Model | None:
        options = request.spec.metadata.get("harness", {})
        if isinstance(options, dict) and options.get("enclave") not in (None, "internal_eng"):
            raise RoutingError("CUSTODY_EGRESS_DENIED")  # only a pool policy ([quota]) knows a model for it
        if routes is not None and routes.applies(request):
            provider, model = routes.select(request, providers.keys()).split("/", 1)
            return providers[provider].build(model)
        name = options.get("model", default_model) if isinstance(options, dict) else None
        if not isinstance(name, str) or "/" not in name:
            return None
        provider, model = name.split("/", 1)
        config = providers.get(provider)
        return None if config is None or not model else config.build(model)

    return model_for
