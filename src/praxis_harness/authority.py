"""Reads the kernel-attached grant view (Praxis ``ExecutionRequest.authority_json``).

A tool grant is one of two capabilities. The nodes of a version 2 graph hold ``mcp`` with action
``call`` and scope ``*``, ``<server>/*`` or ``<server>/<tool>``. Every other process holds ``executor``
with action ``execute`` and scope ``*`` (every tool), ``mcp:<server>`` (every tool of one server) or
``mcp:<server>/<tool>`` (one tool). No view means no grants: everything optional stays closed.
"""

import json
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import Any

from praxis.kernel.capabilities import Resource, scope_contains


@dataclass(frozen=True)
class GrantView:
    grants: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    within: frozenset[str] | None = None  # a profile's MCP scopes: they narrow the grants, never widen them

    @classmethod
    def from_json(cls, raw: str | None) -> "GrantView":
        if not raw:
            return cls()
        data = json.loads(raw)
        if not isinstance(data, list) or not all(isinstance(g, dict) for g in data):
            raise ValueError("invalid_authority_view")
        return cls(tuple(data))

    def _scopes(self, resource: str, action: str) -> set[str]:
        return {str(g.get("scope")) for g in self.grants
                if g.get("resource") == resource and action in (g.get("actions") or [])}

    def allows_network(self) -> bool:
        # Bubblewrap can only share the whole network, so only an unrestricted grant opens it.
        return "*" in self._scopes("network", "connect")

    def reaches_network(self) -> bool:
        return any(g.get("resource") == "network" for g in self.grants)

    def names_hosts(self) -> bool:
        """Grants for single hosts, and none for the whole network: reached through the egress proxy."""
        scopes = self._scopes("network", "connect")
        return bool(scopes) and "*" not in scopes

    def allows_host(self, host: str) -> bool:
        return any(scope_contains(Resource.NETWORK, scope, host) for scope in self._scopes("network", "connect"))

    def narrowed(self, scopes: Iterable[str]) -> "GrantView":
        return GrantView(self.grants, frozenset(scopes))

    @property
    def mcp_scopes(self) -> frozenset[str]:
        """The granted scopes that reach MCP tools, as ``executor`` scopes, before a profile narrows them."""
        scopes = {s for s in self._scopes("executor", "execute") if s == "*" or s.startswith("mcp:")}
        for scope in self._scopes("mcp", "call"):
            server, _, tool = scope.partition("/")
            if scope == "*":
                scopes.add("*")
            elif server and tool:  # a server alone names no tool, to Praxis neither
                scopes.add(f"mcp:{server}" if tool == "*" else f"mcp:{server}/{tool}")
        return frozenset(scopes)

    def allows_tool(self, server: str, tool: str) -> bool:
        names = {"*", f"mcp:{server}", f"mcp:{server}/{tool}"}
        return bool(self.mcp_scopes & names) and (self.within is None or bool(self.within & names))

    def allows_server(self, server: str) -> bool:
        def reaches(scopes: frozenset[str]) -> bool:
            return "*" in scopes or any(s == f"mcp:{server}" or s.startswith(f"mcp:{server}/") for s in scopes)
        return reaches(self.mcp_scopes) and (self.within is None or reaches(self.within))

    def mixes(self, isolated: Collection[str], servers: Collection[str]) -> bool:
        """Whether tools of an ``isolated`` server come with a way out: a network, a secret or a tool of another server.
        This looks at what was granted, whatever a profile makes of it."""
        granted = GrantView(self.grants)
        return any(granted.allows_server(server) for server in isolated) and (
            any(g.get("resource") in ("network", "secret") for g in self.grants)
            or "*" in self.mcp_scopes or any(granted.allows_server(server) for server in servers if server not in isolated))

    def provider_scopes(self) -> list[str]:
        return sorted(s for s in self._scopes("executor", "execute") if s == "*" or s.startswith("provider:"))

    def tool_capability(self, server: str, tool: str) -> str | None:
        """This one tool as a capability to delegate, in the form in which it was granted."""
        if self._scopes("executor", "execute") & {"*", f"mcp:{server}", f"mcp:{server}/{tool}"}:
            return f"executor:execute:mcp:{server}/{tool}"
        return f"mcp:call:{server}/{tool}" if self.allows_tool(server, tool) else None

    def allows_provider(self, provider: str) -> bool:
        """Routing may pick a model provider only through ``executor:execute:provider:<name>`` or ``*``."""
        return bool(self._scopes("executor", "execute") & {"*", f"provider:{provider}"})
