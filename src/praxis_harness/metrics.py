"""Worker metrics (TECHNE-210): Prometheus text at ``GET /metrics``, and OTLP when a collector is configured.

Counters are for the life of this worker process. Values are sums over runs; no process, prompt or secret is in
a label. The cost per verified commit needs the kernel's verdict (``action: verdict`` on the steering endpoint):
until the first approval the series is absent, rather than zero or infinite.
"""

import asyncio
import json
import logging
import os
import time
from collections.abc import Mapping
from typing import Any

import httpx

logger = logging.getLogger(__name__)
CATALOG: dict[str, tuple[str, str]] = {
    "techne_prompt_cache_hit_ratio": ("gauge", "Share of input tokens the provider read from its prompt cache."),
    "techne_input_tokens_total": ("counter", "Input tokens, cached ones included."),
    "techne_cached_input_tokens_total": ("counter", "Input tokens read from the prompt cache."),
    "techne_output_tokens_total": ("counter", "Output tokens."),
    "techne_turns_total": ("counter", "Model turns."),
    "techne_spill_bytes_saved_total": ("counter", "Bytes of tool results kept out of the transcript."),
    "techne_cost_usd_total": ("counter", "Model spend by the configured prices."),
    "techne_verified_commits_total": ("counter", "Runs whose result the kernel verified."),
    "techne_cost_usd_per_verified_commit": ("gauge", "All model spend divided by verified runs."),
    "techne_runs_open": ("gauge", "Runs the kernel still has to collect."),
    "techne_draining": ("gauge", "1 while the worker takes no new work."),
}


class HarnessMetrics:
    def __init__(self) -> None:
        self.started = time.time_ns()
        self.counts: dict[str, float] = {name: 0 for name, (kind, _) in CATALOG.items() if kind == "counter"}
        self.gauges: dict[str, float] = {}
        self.verdicts: set[str] = set()

    def turn(self, usage: Mapping[str, int], cost_usd: float) -> None:
        cached = usage.get("cache_read_input_tokens", 0)
        self.counts["techne_turns_total"] += 1
        self.counts["techne_cached_input_tokens_total"] += cached
        self.counts["techne_input_tokens_total"] += (usage.get("input_tokens", 0) + cached
                                                     + usage.get("cache_creation_input_tokens", 0))
        self.counts["techne_output_tokens_total"] += usage.get("output_tokens", 0)
        self.counts["techne_cost_usd_total"] += cost_usd

    def spilled(self, saved: int) -> None:
        self.counts["techne_spill_bytes_saved_total"] += saved

    def verdict(self, process_id: str, approved: bool) -> None:
        """Count a process's approval once, however often it is reported."""
        if approved and process_id not in self.verdicts:
            self.verdicts.add(process_id)
            self.counts["techne_verified_commits_total"] += 1

    def values(self) -> dict[str, float]:
        found = {**self.counts, **self.gauges}
        if total := found["techne_input_tokens_total"]:
            found["techne_prompt_cache_hit_ratio"] = found["techne_cached_input_tokens_total"] / total
        if verified := found["techne_verified_commits_total"]:
            found["techne_cost_usd_per_verified_commit"] = found["techne_cost_usd_total"] / verified
        return {name: found[name] for name in CATALOG if name in found}

    def render(self) -> str:
        """Prometheus text exposition 0.0.4."""
        lines = []
        for name, value in self.values().items():
            kind, text = CATALOG[name]
            lines += [f"# HELP {name} {text}", f"# TYPE {name} {kind}", f"{name} {value:.10g}"]
        return "\n".join(lines) + "\n"

    def to_otlp(self, service: str) -> dict[str, Any]:
        now = str(time.time_ns())
        metrics: list[dict[str, Any]] = []
        for name, value in self.values().items():
            point = {"startTimeUnixNano": str(self.started), "timeUnixNano": now, "asDouble": value}
            kind = CATALOG[name][0]
            data: dict[str, Any] = {"dataPoints": [point]}
            if kind == "counter":
                data.update({"aggregationTemporality": 2, "isMonotonic": True})
            metrics.append({"name": name, "description": CATALOG[name][1], "gauge" if kind == "gauge" else "sum": data})
        return {"resourceMetrics": [{
            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
            "scopeMetrics": [{"scope": {"name": "techne"}, "metrics": metrics}]}]}


class OTLPExporter:
    """Pushes the metrics to ``<OTEL_EXPORTER_OTLP_ENDPOINT>/v1/metrics``, and once more when it is closed."""

    def __init__(self, metrics: HarnessMetrics, endpoint: str, service: str, interval_s: float = 30.0):
        self.metrics, self.service, self.interval_s = metrics, service, interval_s
        self.url = endpoint.rstrip("/") + "/v1/metrics"
        self.failing = False
        self.task: asyncio.Task[None] | None = None

    @classmethod
    def from_environment(cls, metrics: HarnessMetrics, environ: Mapping[str, str] = os.environ) -> "OTLPExporter | None":
        endpoint = environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
        if not endpoint.startswith(("http://", "https://")):
            return None
        return cls(metrics, endpoint, environ.get("OTEL_SERVICE_NAME", "").strip() or "techne")

    async def push(self) -> None:
        try:
            async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
                answer = await client.post(self.url, content=json.dumps(self.metrics.to_otlp(self.service)),
                                           headers={"content-type": "application/json"})
                answer.raise_for_status()
            self.failing = False
        except httpx.HTTPError as exc:
            if not self.failing:
                logger.warning("metrics are not exported, the collector does not take them: %s", type(exc).__name__)
            self.failing = True

    def start(self) -> None:
        async def run() -> None:
            while True:
                await asyncio.sleep(self.interval_s)
                await self.push()
        self.task = asyncio.create_task(run())

    async def aclose(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        await self.push()
