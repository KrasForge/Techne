"""Prompt-cache invariance: canonical tool-schema sorting, prefix hash verification and cache telemetry (TECHNE-201).

Compatibility subpackage re-exporting from ``praxis_harness.prefix`` and ``praxis_harness.telemetry``.
"""

from praxis_harness.prefix import (
    EPOCH,
    ISO,
    NEAR_S,
    PrefixGuard,
    PrefixMutationError,
    canonical,
    canonical_tools,
    freeze_head,
    volatile,
)
from praxis_harness.telemetry import cache_hit_ratio

__all__ = [
    "EPOCH",
    "ISO",
    "NEAR_S",
    "PrefixGuard",
    "PrefixMutationError",
    "cache_hit_ratio",
    "canonical",
    "canonical_tools",
    "freeze_head",
    "volatile",
]
