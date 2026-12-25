"""Techne: fenced agent harness subpackages and workbench planes.

Harness subpackages (compatibility namespace over ``praxis_harness``): ``prefix_guard``,
``mcp_router``, ``skeleton``, ``spill``, ``egress_proxy``, ``subagents`` and ``worker``.

Workbench planes: local weights (``weights`` / MODEL), capture (``capture`` / CAPTURE),
composition (``compose`` / COMPOSE) and simulation (``sim`` / SIM). Every plane follows the
HARNESS conventions: closed versioned contracts, explicit fail-closed error codes
(``ContractError.code``) and content addressing by SHA-256.
"""
