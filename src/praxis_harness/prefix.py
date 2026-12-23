"""Prompt-cache invariance: canonical bytes and a fail-closed append-only prefix guard."""

import hashlib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

NEAR_S = 36 * 3600  # a timestamp this close to now was rendered by a clock, not written by an author
ISO = re.compile(r"\b(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d(?::\d\d)?)(?:\.\d+)?(Z|[+-]\d\d:?\d\d)?")
EPOCH = re.compile(r"(?<![\w.])(\d{10})(?:\d{3})?(?:\.\d+)?(?![\w.])")


def canonical(value: Any) -> bytes:
    """One byte representation per value: sorted keys, no whitespace, UTF-8."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def _without_cache_markers(value: Any) -> Any:
    # Cache breakpoints move to the newest message each turn; they mark the prefix, not change it.
    if isinstance(value, dict):
        return {k: _without_cache_markers(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [_without_cache_markers(v) for v in value]
    return value


class PrefixMutationError(RuntimeError):
    def __init__(self, where: str):
        self.where = where
        super().__init__(f"prompt prefix mutated: {where}")


def canonical_tools(schemas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The one accepted form of a tool list: sorted by name, every object's keys sorted."""
    tools: list[dict[str, Any]] = json.loads(canonical(sorted(schemas, key=lambda t: str(t["name"]))))
    if len({t["name"] for t in tools}) != len(tools):
        raise ValueError("duplicate_tool_name")
    return tools


def volatile(text: str, now: float | None = None) -> str | None:
    """The first timestamp in ``text`` close to the present, or None. A date an author wrote into a pinned
    playbook stays legal; a rendered clock does not."""
    now = time.time() if now is None else now
    for match in ISO.finditer(text):
        try:
            zone = (match[3] or "+00:00").replace("Z", "+00:00")
            moment = datetime.fromisoformat(f"{match[1]}T{match[2]}{zone}")
            if abs(moment - datetime.fromtimestamp(now, timezone.utc)) < timedelta(seconds=NEAR_S):
                return match[0]
        except ValueError:
            continue
    for match in EPOCH.finditer(text):
        if abs(int(match[1]) - now) < NEAR_S:
            return match[0]
    return None


def freeze_head(system: str, tools: list[dict[str, Any]], now: float | None = None) -> str:
    """Check a head before it is frozen and return its digest: tools in canonical order, keys sorted, no clock."""
    if json.dumps(tools, separators=(",", ":"), ensure_ascii=False).encode() != canonical(canonical_tools(tools)):
        raise PrefixMutationError("tools_not_canonical")
    for where, text in (("system", system), ("tools", canonical(tools).decode())):
        if (found := volatile(text, now)) is not None:
            raise PrefixMutationError(f"{where}_timestamp:{found}")
    return hashlib.sha256(canonical({"system": system, "tools": tools})).hexdigest()


class PrefixGuard:
    """Asserts every request extends the previous one without changing a byte before it.

    The frozen head (system constitution and fixed tool schemas, as the provider encodes them)
    is hashed on turn 1 as ``prefix_sha256``; every later turn must reproduce it exactly. The
    encoded message list of each turn must start with the previous turn's message list.
    """

    def __init__(self) -> None:
        self.prefix_sha256: str | None = None
        self._messages: list[bytes] = []

    def check(self, head: Any, messages: list[Any]) -> None:
        digest = hashlib.sha256(canonical(_without_cache_markers(head))).hexdigest()
        if self.prefix_sha256 is None:
            self.prefix_sha256 = digest
        elif digest != self.prefix_sha256:
            raise PrefixMutationError("head")
        encoded = [canonical(_without_cache_markers(m)) for m in messages]
        if len(encoded) < len(self._messages):
            raise PrefixMutationError("messages_truncated")
        for index, (before, now) in enumerate(zip(self._messages, encoded)):
            if before != now:
                raise PrefixMutationError(f"message_{index}")
        self._messages = encoded
