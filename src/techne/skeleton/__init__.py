"""Tree-sitter signature skeletonizer for compact code orientation (TECHNE-202).

Compatibility subpackage re-exporting from ``praxis_harness.skeleton``.
"""

from praxis_harness.skeleton import (
    BODIES,
    FUNCTIONS,
    SUFFIXES,
    SkeletonError,
    language_of,
    skeletonize,
)

__all__ = [
    "BODIES",
    "FUNCTIONS",
    "SUFFIXES",
    "SkeletonError",
    "language_of",
    "skeletonize",
]
