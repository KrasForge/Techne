"""TECHNE-203: a run reaches the tools its grant and its phase name, and no others."""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from praxis_harness.authority import GrantView
from praxis_harness.bridge import Bridge, BridgeError, Connector
from praxis_harness.fence import Fence

SERVER = str(Path(__file__).parent / "fixtures" / "suite_mcp.py")


def view(*scopes):
    return GrantView(tuple({"resource": "executor", "actions": ["execute"], "scope": s} for s in scopes))


def suite(log, *names):
    return {n: Connector(n, "stdio", command=(sys.executable, SERVER, n, str(log)), discovery="live") for n in names}


def called(log):
    return [tuple(json.loads(line)) for line in log.read_text().splitlines()] if log.exists() else []


def test_an_ungranted_call_is_refused_before_anything_connects(tmp_path):
    log = tmp_path / "log"
    research = view("mcp:metron/query_published_vintage", "mcp:noesis/search")
    bridge = Bridge(suite(log, "metron", "noesis"), research, Fence(1))

    async def go():
        with pytest.raises(BridgeError, match="capability_not_granted"):
            await bridge.invoke("metron", "execute_backfill", {"asset": "prices"})
        assert not bridge.sessions
        try:
            assert [t.name for t in await bridge.list_tools("metron")] == ["query_published_vintage"]
            assert await bridge.list_tools("laplace") == []
            assert await bridge.schema("metron", "execute_backfill") == {"error": "not_found"}
            found = await bridge.discover("backfill query search")
            assert {s: [r[0] for r in rows] for s, rows in found["servers"].items()} == {
                "metron": ["query_published_vintage"], "noesis": ["search"]}
        finally:
            await bridge.aclose()
    asyncio.run(go())
    assert called(log) == []


def test_a_tool_outside_the_phase_is_neither_listed_nor_called(tmp_path):
    log = tmp_path / "log"
    bridge = Bridge(suite(log, "laplace", "logos"), view("*"), Fence(1), phase=frozenset({"laplace/where", "logos"}))

    async def go():
        with pytest.raises(BridgeError, match="capability_not_in_phase"):
            await bridge.invoke("laplace", "resume", {})
        assert not bridge.sessions
        try:
            assert [t.name for t in await bridge.list_tools("laplace")] == ["where"]
            assert await bridge.schema("laplace", "resume") == {"error": "not_found"}
            assert await bridge.invoke("logos", "run_z3_check", {}) == {"ok": "run_z3_check"}
        finally:
            await bridge.aclose()
    asyncio.run(go())
    assert called(log) == [("logos", "run_z3_check")]


def test_servers_are_searched_at_once_and_a_dead_one_hides_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr("praxis_harness.bridge.CONNECT_S", 3.0)
    connectors = suite(tmp_path / "log", "metron", "noesis")
    connectors["gone"] = Connector("gone", "stdio", command=(sys.executable, "-c", "raise SystemExit(1)"), discovery="live")
    connectors["mute"] = Connector("mute", "stdio", command=("sleep", "30"), discovery="live")
    bridge = Bridge(connectors, view("*"), Fence(1))

    async def go():
        loop = asyncio.get_running_loop()
        start = loop.time()
        try:
            found = await bridge.discover("search query")
            assert loop.time() - start < 5  # both timeouts together, not one after the other
            assert found["unavailable"] == ["gone", "mute"] and set(found["servers"]) == {"metron", "noesis"}
            with pytest.raises(BridgeError, match="server_unavailable"):
                await bridge.invoke("gone", "x", {})
            assert await bridge.invoke("noesis", "search", {}) == {"ok": "search"}
        finally:
            await bridge.aclose()
    asyncio.run(go())


def test_a_server_that_dies_during_a_call_is_an_error_and_not_a_hang(tmp_path):
    bridge = Bridge(suite(tmp_path / "log", "crash"), view("*"), Fence(1))

    async def go():
        try:
            with pytest.raises(BridgeError):
                await asyncio.wait_for(bridge.invoke("crash", "die", {}), 10)
        finally:
            await bridge.aclose()
    asyncio.run(go())
