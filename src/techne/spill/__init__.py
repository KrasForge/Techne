"""Universal >2 KiB tool-output spill interceptor and artifact slice reader (TECHNE-202, HARNESS-03).

Compatibility subpackage re-exporting from ``praxis_harness.spill``.
"""

from praxis_harness.spill import (
    MAX_SKELETON,
    SPILL_BYTES,
    SPILL_DIR,
    TROUBLE,
    URI,
    SpillError,
    Writable,
    prune,
    read_slice,
    schema_summary,
    size,
    spill,
    text_summary,
)

__all__ = [
    "MAX_SKELETON",
    "SPILL_BYTES",
    "SPILL_DIR",
    "TROUBLE",
    "URI",
    "SpillError",
    "Writable",
    "prune",
    "read_slice",
    "schema_summary",
    "size",
    "spill",
    "text_summary",
]
