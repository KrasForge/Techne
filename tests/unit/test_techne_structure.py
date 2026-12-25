"""Unit tests for v2.0 Techne package layout, `techne serve`, 11-phase security-auditor, and core primitives."""

import json
import sys
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

import praxis_harness.authority as ph_authority
import praxis_harness.bridge as ph_bridge
import praxis_harness.cli as ph_cli
import praxis_harness.egress as ph_egress
import praxis_harness.fanout as ph_fanout
import praxis_harness.fence as ph_fence
import praxis_harness.prefix as ph_prefix
import praxis_harness.scrub as ph_scrub
import praxis_harness.skeleton as ph_skeleton
import praxis_harness.spill as ph_spill
import praxis_harness.worker as ph_worker
import techne.egress_proxy as egress_proxy
import techne.mcp_router as mcp_router
import techne.prefix_guard as prefix_guard
import techne.skeleton as skeleton
import techne.spill as spill_mod
import techne.subagents as subagents
import techne.worker as worker_mod
from techne.cli import main

ROOT = Path(__file__).parents[2]
PLAYBOOK_SCHEMA = Draft202012Validator(json.loads((ROOT / "schemas" / "techne.playbook-v1.json").read_text()))


def test_spec_compatibility_subpackages_reexport_praxis_harness_symbols():
    assert prefix_guard.PrefixGuard is ph_prefix.PrefixGuard
    assert prefix_guard.PrefixMutationError is ph_prefix.PrefixMutationError
    assert prefix_guard.canonical_tools is ph_prefix.canonical_tools
    assert prefix_guard.freeze_head is ph_prefix.freeze_head

    assert mcp_router.Bridge is ph_bridge.Bridge
    assert mcp_router.BridgeError is ph_bridge.BridgeError
    assert mcp_router.Connector is ph_bridge.Connector
    assert mcp_router.GrantView is ph_authority.GrantView

    assert skeleton.skeletonize is ph_skeleton.skeletonize
    assert skeleton.language_of is ph_skeleton.language_of

    assert spill_mod.spill is ph_spill.spill
    assert spill_mod.read_slice is ph_spill.read_slice
    assert spill_mod.SPILL_BYTES == 2048

    assert egress_proxy.EgressProxy is ph_egress.EgressProxy
    assert egress_proxy.Phantom is ph_egress.Phantom
    assert egress_proxy.EgressForbidden is ph_egress.EgressForbidden
    assert egress_proxy.SecretScrubber is ph_scrub.SecretScrubber

    assert subagents.reduce_lanes is ph_fanout.reduce_lanes
    assert subagents.parse_output is ph_fanout.parse_output
    assert subagents.validator is ph_fanout.validator

    assert worker_mod.HarnessWorker is ph_worker.HarnessWorker
    assert worker_mod.Fence is ph_fence.Fence
    assert worker_mod.FenceRevoked is ph_fence.FenceRevoked
    assert worker_mod.serve is ph_cli.serve
    assert worker_mod.load_config is ph_cli.load_config


def test_techne_serve_delegates_to_praxis_harness_worker_cli(tmp_path, monkeypatch, capsys):
    captured: list[list[str] | None] = []

    def fake_worker_main(argv: list[str] | None = None) -> int:
        captured.append(argv)
        return 0

    config = tmp_path / "worker.toml"
    config.write_text('worker_id = "w"\n')
    monkeypatch.setattr(ph_cli, "main", fake_worker_main)
    assert main(["serve", "--config", str(config)]) == 0
    assert captured == [["serve", "--config", str(config)]]

    # Without monkeypatch, missing required worker tokens fail closed with exit 2.
    monkeypatch.undo()
    assert main(["serve", "--config", str(config)]) == 2
    assert "invalid config" in capsys.readouterr().err


def test_security_auditor_profile_aligns_with_11_audit_core_phases():
    profile = mcp_router.load_profile(ROOT / "profiles" / "security-auditor.toml")
    expected_phases = [f"p{n}" for n in range(11)]
    assert list(profile.phases) == expected_phases
    assert profile.first_phase == "p0"
    assert set().union(*profile.phases.values()) == set(profile.scopes)
    assert "audit-core/fork_test" not in profile.scopes
    assert "audit-core/disclosure" not in profile.scopes

    # Validate TOML structure against schemas/techne.playbook-v1.json and CLI linter.
    import tomllib

    PLAYBOOK_SCHEMA.validate(tomllib.loads((ROOT / "profiles" / "security-auditor.toml").read_text()))
    assert main(["playbook", "lint", str(ROOT / "profiles" / "security-auditor.toml")]) == 0


def test_prefix_byte_stability_and_canonical_tool_order():
    tools = prefix_guard.canonical_tools([
        {"name": "z_tool", "parameters": {"b": 2, "a": 1}},
        {"name": "a_tool", "parameters": {"y": 9, "x": 8}},
    ])
    assert [t["name"] for t in tools] == ["a_tool", "z_tool"]
    digest = prefix_guard.freeze_head("static constitution", tools)
    assert len(digest) == 64

    guard = prefix_guard.PrefixGuard()
    head = {"system": "static constitution", "tools": tools}
    messages = [{"role": "user", "content": "turn 0"}]
    for turn in range(20):
        guard.check(head, messages)
        messages.append({"role": "assistant", "content": f"reply {turn}"})
    assert guard.prefix_sha256 is not None and len(guard.prefix_sha256) == 64


def test_spill_truncation_fidelity_and_skeleton_preview(tmp_path):
    code = "\n".join(
        f"def fn_{i}(x: int) -> int:\n    a = x + {i}\n    b = a * 2\n    return b\n"
        for i in range(60)
    )
    fence = worker_mod.Fence(1)
    handle = spill_mod.spill(tmp_path, fence, code, hint="module.py")
    assert handle["schema"] == "techne.spill-digest-v1"
    assert spill_mod.size(handle) <= spill_mod.SPILL_BYTES
    assert "def fn_0(x: int) -> int:" in handle["head_preview"]
    assert "a = x + 0" not in handle["head_preview"]

    sliced = spill_mod.read_slice(tmp_path, f"{handle['uri']}#lines=1..4")
    assert "a = x + 0" in sliced["content"]
    assert skeleton.skeletonize("fn main() {\n    let x = 1;\n    println!(\"{x}\");\n}\n", "rust") == \
        "fn main() { /* 2 lines */ }\n"


def test_scope_intersection_via_grant_view_and_subagent_reducer(tmp_path):
    grants = mcp_router.GrantView((
        {"resource": "executor", "actions": ["execute"], "scope": "mcp:noesis/search"},
        {"resource": "mcp", "actions": ["call"], "scope": "audit-core/*"},
    ))
    assert grants.allows_tool("noesis", "search") is True
    assert grants.allows_tool("noesis", "add") is False
    assert grants.allows_tool("audit-core", "surface_scan") is True
    assert grants.allows_tool("metron", "execute_backfill") is False
    narrowed = grants.narrowed(["mcp:noesis/search"])
    assert narrowed.allows_tool("noesis", "search") is True
    assert narrowed.allows_tool("audit-core", "surface_scan") is False

    reduced = subagents.reduce_lanes(
        [{"child_id": f"c{i}", "output": {"items": [f"v-{i}-{j}" for j in range(200)]}} for i in range(10)],
        tmp_path,
        worker_mod.Fence(1),
    )
    assert reduced["ok"] == 10 and reduced["rejected"] == 0
    assert spill_mod.size(reduced) < 8 * 1024
    assert sys.version_info >= (3, 12)
    with pytest.raises(subagents.OutputError, match="output_not_json"):
        subagents.parse_output("not json", subagents.validator({"type": "object"}))
