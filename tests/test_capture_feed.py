"""CAPTURE-04: watermarked handoff to Noesis and Modulo, plus the MCP surface."""

import asyncio
import base64
import io
import json
import os
import random
import signal
import subprocess
import sys
import time
import wave
from pathlib import Path

import httpx
import pytest

from praxis_harness.authority import GrantView
from praxis_harness.bridge import Bridge, BridgeError, Connector
from praxis_harness.fence import Fence
from praxis_harness.tools import WorkspaceTools
from techne.capture.archive import Archive
from techne.capture.extract import AudioPipeline, SpectralDiarizer, extract_pdf
from techne.capture.feed import Feed, FeedApplication, SQLiteSink
from techne.contract import ContractError

from capture_fixtures import ToneTranscriber, dialogue_wav, paper_pdf, wav

FIXTURES = Path(__file__).parent / "fixtures"
AT = "2026-12-18T09:30:00Z"


def populate(archive, count=60):
    kinds = [("application/pdf", "file:///papers/p{}.pdf"), ("text/html", "https://news.example/{}"),
             ("audio/wav", "device:mic-0"), ("text/x-highlight+json", "https://blog.example/{}"),
             ("text/plain", "clipboard"), ("image/png", "device:screen")]
    ids = {"noesis": set(), "modulo": set()}
    for i in range(count):
        mime, source = kinds[i % len(kinds)]
        data = wav(0.05) if mime == "audio/wav" else f"payload {i}".encode()
        capture = archive.ingest(data, mime, f"2026-12-18T09:{i // 60:02d}:{i % 60:02d}Z", source.format(i), "p1")
        ids["noesis" if mime in ("application/pdf", "text/html") else "modulo"].add(capture.capture_id)
    return ids


def test_items_route_with_raw_lineage_and_cursors_are_opaque_and_tamper_evident(tmp_path):
    archive = Archive(tmp_path)
    ids = populate(archive, 12)
    feed = Feed(archive, b"feed-secret")
    first = feed.capture_poll(None, 5)
    assert len(first["items"]) == 5 and first["has_more"]
    rest = feed.capture_poll(first["next_cursor"], 100)
    items = first["items"] + rest["items"]
    assert not rest["has_more"] and len(items) == 12
    assert {i["capture_id"] for i in items if i["route"] == "noesis"} == ids["noesis"]
    assert {i["capture_id"] for i in items if i["route"] == "modulo"} == ids["modulo"]
    assert all(i["lineage"]["raw_snapshot"]["sha256"] == i["capture"]["sha256"] for i in items)
    assert feed.capture_poll(rest["next_cursor"])["items"] == []                    # caught up
    body, tag = first["next_cursor"].split(".")
    forged = base64.urlsafe_b64encode(b'{"seq":0,"v":1}').decode().rstrip("=") + "." + tag
    for bad in (forged, first["next_cursor"][:-1] + "0", "garbage"):
        with pytest.raises(ContractError) as caught:
            feed.capture_poll(bad)
        assert caught.value.code == "invalid_cursor"


def test_a_consumer_killed_mid_sync_resumes_with_zero_gaps_and_zero_duplicates(tmp_path):
    archive = Archive(tmp_path / "archive")
    expected = populate(archive, 90)
    rng = random.Random(11)
    for _ in range(6):
        child = subprocess.Popen([sys.executable, str(FIXTURES / "feed_consumer.py"), str(tmp_path)],
                                 stdout=subprocess.PIPE)
        assert child.stdout.readline().strip() == b"ready"
        time.sleep(rng.uniform(0.02, 0.08))
        os.kill(child.pid, signal.SIGKILL)
        child.wait()
    final = subprocess.run([sys.executable, str(FIXTURES / "feed_consumer.py"), str(tmp_path)],
                           capture_output=True, timeout=120)
    assert final.stdout.split()[-1] == b"drained"
    noesis, modulo = SQLiteSink(tmp_path / "noesis.db", "noesis_ingest"), SQLiteSink(tmp_path / "modulo.db", "modulo_inbox")
    assert set(noesis.ids()) == expected["noesis"] and len(noesis.ids()) == len(expected["noesis"])   # no gap, no dup
    assert set(modulo.ids()) == expected["modulo"] and len(modulo.ids()) == len(expected["modulo"])
    deliveries = [json.loads(line) for line in (tmp_path / "deliveries.log").read_text().splitlines()]
    assert len(deliveries) >= 90                       # at-least-once: kills cause redeliveries, never loss


def test_the_http_feed_refuses_unauthenticated_access(tmp_path):
    archive = Archive(tmp_path)
    populate(archive, 3)
    with pytest.raises(ContractError):
        FeedApplication(Feed(archive, b"s"), "")
    app = FeedApplication(Feed(archive, b"s"), "token-1")

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://feed") as client:
            anonymous = await client.get("/v1/captures/poll")
            wrong = await client.get("/v1/captures/poll", headers={"authorization": "Bearer nope"})
            ok = await client.get("/v1/captures/poll?limit=2", headers={"authorization": "Bearer token-1"})
            return anonymous.status_code, wrong.status_code, ok.json()
    anonymous, wrong, ok = asyncio.run(go())
    assert (anonymous, wrong) == (401, 401) and len(ok["items"]) == 2 and ok["has_more"]


def test_techne_reads_a_bounded_verified_span_and_a_spilled_clip_over_mcp(tmp_path):
    archive = Archive(tmp_path / "archive")
    pdf = archive.ingest(paper_pdf(), "application/pdf", AT, "file:///papers/tariffs.pdf", "p1")
    paragraphs = [i for i in extract_pdf(archive, pdf) if i["kind"] == "paragraph"]
    audio = archive.ingest(dialogue_wav(), "audio/wav", AT, "device:meeting-room", "p1")
    segments = AudioPipeline(SpectralDiarizer(), ToneTranscriber()).run(archive, audio)
    archive.close()
    connector = Connector("techne-capture", "stdio", discovery="live",
                          command=(sys.executable, "-m", "techne.capture.mcp", "--archive", str(tmp_path / "archive")))
    grants = GrantView.from_json(json.dumps([{"resource": "executor", "actions": ["execute"],
                                              "scope": "mcp:techne-capture/get_span"},
                                             {"resource": "executor", "actions": ["execute"],
                                              "scope": "mcp:techne-capture/extract_clip"}]))
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    async def go():
        bridge = Bridge({connector.name: connector}, grants, Fence(1))
        try:
            span = await bridge.invoke("techne-capture", "get_span", {"derived_id": paragraphs[0]["derived_id"]})
            clip = json.loads(await WorkspaceTools(workspace, None, Fence(1), bridge).call("invoke_capability", {
                "server": "techne-capture", "tool": "extract_clip", "arguments": {"derived_id": segments[1]["derived_id"]}}))
            try:
                await bridge.invoke("techne-capture", "search_captures", {"query": "tariff"})
                denied = None
            except BridgeError as exc:
                denied = exc.code
            return span, clip, denied
        finally:
            await bridge.aclose()
    span, clip, denied = asyncio.run(go())
    assert len(json.dumps(span)) < 2048 and span["verified"] is True              # inline and bounded
    assert span["text"] == paragraphs[0]["payload"]["text"] and span["locator"] == paragraphs[0]["locator"]
    assert clip["path"].startswith(".praxis/artifacts/") and clip["byte_size"] > 2048   # spilled cleanly
    spilled = json.loads((workspace / clip["path"]).read_text())
    assert spilled["verified"] is True and spilled["locator"] == segments[1]["locator"]
    with wave.open(io.BytesIO(base64.b64decode(spilled["base64"]))) as reader:
        locator = segments[1]["locator"]
        assert reader.getnframes() == (locator["end_ms"] - locator["start_ms"]) * 16
    assert denied == "capability_not_granted"
