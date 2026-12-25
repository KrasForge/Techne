"""Capability-filtering MCP multiplexer and phase-gating controller (TECHNE-203, TECHNE-209).

Compatibility subpackage re-exporting from ``praxis_harness.bridge``, ``praxis_harness.authority``,
``praxis_harness.profiles`` and ``praxis_harness.executor``.
"""

from praxis_harness.authority import GrantView
from praxis_harness.bridge import (
    CONNECT_S,
    MAX_ROWS,
    WORKSPACE,
    Bridge,
    BridgeError,
    Connector,
    http_client_factory,
)
from praxis_harness.executor import phase_of
from praxis_harness.profiles import Profile, ProfileError, ProfileLibrary, load_profile

__all__ = [
    "CONNECT_S",
    "MAX_ROWS",
    "WORKSPACE",
    "Bridge",
    "BridgeError",
    "Connector",
    "GrantView",
    "Profile",
    "ProfileError",
    "ProfileLibrary",
    "http_client_factory",
    "load_profile",
    "phase_of",
]
