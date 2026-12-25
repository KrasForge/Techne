"""Plane 4: computational modeling, simulation (SIM-01..04), and native Chora C++17 adapter (ADR-0017 / TECHNE-130)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from techne.sim.chora import (
        CHORA_CSR_SCHEMA,
        CHORA_MODEL_SCHEMA,
        CHORA_RECEIPT_SCHEMA,
        CHORA_SPILL_LIMIT,
        CHORA_TOOL_REGISTRY,
        CHORA_TOOL_SCHEMAS,
        CHORA_VP1_MAGIC,
        CHORA_VP1_RECORD_STRIDE,
        CHORA_WITNESS_SCHEMA,
        DEFAULT_CHORA_ENDPOINT,
        LOCAL_BACKEND_BINARY_SHA256,
        VALID_CHORA_LANES,
        VALID_CHORA_STATUSES,
        VALID_CSR_OPERATORS,
        VALID_MODEL_MODES,
        VALID_SAMPLERS,
        VALID_SOURCE_KINDS,
        ChoraSimAdapter,
        ChoraTransport,
        build_chora_mcp_server,
        classify_chora_lane,
        compute_provenance_merkle_root,
        contain_chora_output,
        validate_csr_manifest,
        validate_model_manifest,
    )

__all__ = [
    "CHORA_CSR_SCHEMA",
    "CHORA_MODEL_SCHEMA",
    "CHORA_RECEIPT_SCHEMA",
    "CHORA_SPILL_LIMIT",
    "CHORA_TOOL_REGISTRY",
    "CHORA_TOOL_SCHEMAS",
    "CHORA_VP1_MAGIC",
    "CHORA_VP1_RECORD_STRIDE",
    "CHORA_WITNESS_SCHEMA",
    "DEFAULT_CHORA_ENDPOINT",
    "LOCAL_BACKEND_BINARY_SHA256",
    "VALID_CHORA_LANES",
    "VALID_CHORA_STATUSES",
    "VALID_CSR_OPERATORS",
    "VALID_MODEL_MODES",
    "VALID_SAMPLERS",
    "VALID_SOURCE_KINDS",
    "ChoraSimAdapter",
    "ChoraTransport",
    "build_chora_mcp_server",
    "classify_chora_lane",
    "compute_provenance_merkle_root",
    "contain_chora_output",
    "validate_csr_manifest",
    "validate_model_manifest",
]

_CHORA_EXPORTS: frozenset[str] = frozenset(__all__)


def __getattr__(name: str) -> Any:
    if name in _CHORA_EXPORTS:
        from techne.sim import chora as _chora

        return getattr(_chora, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
