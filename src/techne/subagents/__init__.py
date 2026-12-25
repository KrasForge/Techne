"""Isolated-context specialist subagent fan-out and typed synthesis reducer (TECHNE-204).

Compatibility subpackage re-exporting from ``praxis_harness.fanout``.
"""

from praxis_harness.fanout import (
    FANOUT_BYTES,
    FENCED,
    INSTRUCTION,
    MAX_LANES,
    MAX_SCHEMA,
    OutputError,
    parse_output,
    reduce_lanes,
    validator,
)

__all__ = [
    "FANOUT_BYTES",
    "FENCED",
    "INSTRUCTION",
    "MAX_LANES",
    "MAX_SCHEMA",
    "OutputError",
    "parse_output",
    "reduce_lanes",
    "validator",
]
