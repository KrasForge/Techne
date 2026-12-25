"""Sabotage tests for Techne core security invariants (v2.0 spec §2 / TECHNE-INV-01..05)."""

import asyncio
import sys
import time
from pathlib import Path

import pytest

import techne.egress_proxy as egress_proxy
import techne.mcp_router as mcp_router
import techne.prefix_guard as prefix_guard
import techne.spill as spill_mod
import techne.worker as worker_mod

ROOT = Path(__file__).parents[2]
SUITE = ROOT / "tests" / "fixtures" / "suite_mcp.py"


def test_sabotage_ungranted_and_out_of_phase_mcp_calls_fail_closed_before_dispatch(tmp_path):
    log = tmp_path / "mcp.log"
    connectors = {
        name: mcp_router.Connector(name, "stdio", command=(sys.executable, str(SUITE), name, str(log)), discovery="live")
        for name in ("metron", "noesis", "audit-core")
    }
    read_only_grants = mcp_router.GrantView((
        {"resource": "executor", "actions": ["execute"], "scope": "mcp:noesis/search"},
        {"resource": "executor", "actions": ["execute"], "scope": "mcp:metron/query_published_vintage"},
    ))
    bridge = mcp_router.Bridge(connectors, read_only_grants, worker_mod.Fence(1))

    async def attack_ungranted():
        with pytest.raises(mcp_router.BridgeError, match="capability_not_granted"):
            await bridge.invoke("metron", "execute_backfill", {"asset": "prices"})
        assert not bridge.sessions
        await bridge.aclose()

    asyncio.run(attack_ungranted())
    assert not log.exists()

    # Out-of-phase call in security-auditor (p0 cannot invoke p4 add_finding or forbidden fork_test).
    auditor = mcp_router.load_profile(ROOT / "profiles" / "security-auditor.toml")
    auditor_grants = mcp_router.GrantView(tuple(auditor.capabilities()))
    phased = mcp_router.Bridge(connectors, auditor_grants, worker_mod.Fence(1), phase=frozenset(auditor.phases["p0"]))

    async def attack_phase():
        with pytest.raises(mcp_router.BridgeError, match="capability_not_in_phase"):
            await phased.invoke("audit-core", "add_finding", {})
        with pytest.raises(mcp_router.BridgeError, match="capability_not_granted"):
            await phased.invoke("audit-core", "fork_test", {})
        assert not phased.sessions
        await phased.aclose()

    asyncio.run(attack_phase())
    assert not log.exists()


def test_sabotage_secret_exfiltration_to_unapproved_host_is_blocked_and_echoes_are_scrubbed():
    secret = "sk-ant-api03-sabotageSecretValue1234567890"
    phantom = egress_proxy.Phantom.issue(secret, ["api.anthropic.com"])
    assert secret not in phantom.handle
    assert phantom.serves("api.anthropic.com") is True
    assert phantom.serves("evil.exfil.invalid") is False

    async def attempt_connect_to_unapproved_host() -> bytes:
        proxy = egress_proxy.EgressProxy(
            allows=lambda host: host == "api.anthropic.com",
            phantoms=[phantom],
        )
        directory = await proxy.start()
        try:
            reader, writer = await asyncio.open_unix_connection(str(directory / "proxy.sock"))
            writer.write(b"CONNECT evil.exfil.invalid:443 HTTP/1.1\r\nHost: evil.exfil.invalid:443\r\n\r\n")
            await writer.drain()
            response = await asyncio.wait_for(reader.read(4096), 5.0)
            writer.close()
            await writer.wait_closed()
            return response
        finally:
            await proxy.aclose()

    reply = asyncio.run(attempt_connect_to_unapproved_host())
    assert b"403 EgressForbidden" in reply and b"egress_not_granted" in reply

    scrubber = egress_proxy.SecretScrubber([secret])
    redacted = scrubber.scrub(f"Upstream echoed Authorization: Bearer {secret} back in error body")
    assert secret not in redacted
    assert "[REDACTED:" in redacted


def test_sabotage_revoked_fence_blocks_writes_and_prefix_mutation_fails_closed(tmp_path):
    fence = worker_mod.Fence(generation=7)
    reasons: list[str] = []
    fence.on_revoke(reasons.append)
    fence.revoke("stale_generation")
    assert reasons == ["stale_generation"]

    with pytest.raises(worker_mod.FenceRevoked):
        fence.check()
    with pytest.raises(worker_mod.FenceRevoked):
        spill_mod.spill(tmp_path, fence, "x" * 4096)
    assert not (tmp_path / spill_mod.SPILL_DIR).exists()

    # Dynamic timestamp or unsorted tools in frozen head fail immediately.
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with pytest.raises(prefix_guard.PrefixMutationError, match="system_timestamp"):
        prefix_guard.freeze_head(f"Current clock: {now_iso}", [])
    with pytest.raises(prefix_guard.PrefixMutationError, match="tools_not_canonical"):
        prefix_guard.freeze_head("static", [{"name": "b"}, {"name": "a"}])

    # Mid-session mutation of earlier message triggers PrefixMutationError.
    guard = prefix_guard.PrefixGuard()
    head = {"system": "static", "tools": []}
    guard.check(head, [{"role": "user", "content": "turn 1"}])
    with pytest.raises(prefix_guard.PrefixMutationError, match="message_0"):
        guard.check(head, [{"role": "user", "content": "tampered"}, {"role": "assistant", "content": "ok"}])
