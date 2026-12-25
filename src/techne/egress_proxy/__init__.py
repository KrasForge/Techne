"""Host-side UNIX-socket egress proxy, phantom credential injector and secret scrubber (TECHNE-205, TECHNE-206).

Compatibility subpackage re-exporting from ``praxis_harness.egress``, ``praxis_harness.scrub``
and ``praxis_harness.secrets``.
"""

from praxis_harness.egress import (
    CONNECT_TIMEOUT_S,
    CREDENTIAL_HEADERS,
    HEAD_LIMIT,
    HOP_HEADERS,
    MAX_REQUEST,
    MOUNT,
    PROXY_ENV,
    PROXY_URL,
    RELAY,
    RELAY_PORT,
    EgressForbidden,
    EgressProxy,
    Phantom,
)
from praxis_harness.scrub import SecretScrubber, StreamScrubber, entropy, is_mnemonic, marker
from praxis_harness.secrets import EnvironmentSecrets

__all__ = [
    "CONNECT_TIMEOUT_S",
    "CREDENTIAL_HEADERS",
    "HEAD_LIMIT",
    "HOP_HEADERS",
    "MAX_REQUEST",
    "MOUNT",
    "PROXY_ENV",
    "PROXY_URL",
    "RELAY",
    "RELAY_PORT",
    "EgressForbidden",
    "EgressProxy",
    "EnvironmentSecrets",
    "Phantom",
    "SecretScrubber",
    "StreamScrubber",
    "entropy",
    "is_mnemonic",
    "marker",
]
