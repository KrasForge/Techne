"""TECHNE-206: no secret back into the transcript or onto the disk."""

import asyncio
import json
import time

import pytest
from praxis.executors.protocol import ExecutionRequest
from praxis.kernel.spec import ProcessSpec
from praxis.observability.redaction import RedactionPolicy
from praxis.storage.sqlite import SQLiteStore
from praxis.workspaces.local import LocalWorkspaces

from praxis_harness.checkpoint import CheckpointStore
from praxis_harness.executor import AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall
from praxis_harness.scrub import SecretScrubber, StreamScrubber, marker

from conftest import requires_bwrap

SECRET = "live-key-0d9f8e7c6b5a4f3e2d1c"


def agent(tmp_path, turns, scrubber=None):
    workspaces = LocalWorkspaces(tmp_path / "ws")
    handle = workspaces.create("p")
    model = ScriptedModel(turns)
    store = CheckpointStore(SQLiteStore(tmp_path / "harness.db"))
    executor = AgentExecutor(workspaces, Fence(1), lambda request: model, checkpoints=store, redaction=RedactionPolicy(),
                             secret_bindings={"API_KEY": "service/api"}, scrubber=scrubber)
    executor.bind_secrets(lambda request, bindings: {"API_KEY": SECRET})
    request = ExecutionRequest("p", "a", ProcessSpec(f"use {SECRET} well", "harness"), handle.workspace_id,
                               workspaces.path_for(handle, "p"))

    async def go():
        control = await executor.start(request)
        return control, await executor.collect_result("a") if control.applied else None
    control, outcome = asyncio.run(go())
    return control, outcome, model, request.workspace_path


SEEDS = {
    "api_key": "sk-ant-api03-AbCdEf0123456789xyzXYZ", "github_token": "ghp_0123456789abcdefghijABCDEFGHIJ",
    "rpc_url": "https://mainnet.infura.io/v3/0123456789abcdef0123456789abcdef",
    "mnemonic": "legal winner thank year wave sausage worth useful legal winner thank yellow",
    "aws_key": "AKIAIOSFODNN7EXAMPLE"}


@requires_bwrap
def test_no_seeded_secret_reaches_the_model_or_the_disk(tmp_path):
    echo = "\n".join([*SEEDS.values(), "Authorization: Bearer abcdef0123456789ABCDEF", f"known {SECRET}",
                      'db_password = "k3J8sQ0vN5xZ1bT7yR2m"', "commit 9cef23c0a1b2c3d4e5f60718293a4b5c6d7e8f90"])
    control, outcome, model, workspace = agent(tmp_path, [
        ModelTurn(text=f"I will use {SEEDS['api_key']}", tool_calls=(
            ToolCall("1", "workspace_exec", {"argv": ["printf", "%s", echo]}),)),
        ModelTurn(text=f"The key is {SECRET}")])
    assert outcome.stdout == f"The key is {marker('secret', SECRET)}"
    disk = b"".join(p.read_bytes() for p in tmp_path.glob("harness.db*")) \
        + b"".join(p.read_bytes() for p in workspace.rglob("*") if p.is_file())
    for place in (json.dumps(model.calls).encode(), disk, outcome.stdout.encode()):
        for secret in (*SEEDS.values(), SECRET, "abcdef0123456789ABCDEF", "k3J8sQ0vN5xZ1bT7yR2m"):
            assert secret.encode() not in place, secret
    seen = json.dumps(model.calls)
    for kind, secret in SEEDS.items():
        assert marker(kind, secret) in seen, kind
    assert "9cef23c0a1b2c3d4e5f60718293a4b5c6d7e8f90" in seen  # a hash is no secret


def test_a_secret_split_over_chunks_is_still_found():
    for cut in range(1, len(SECRET)):
        stream = StreamScrubber([SECRET])
        raw = f"a {SECRET} b".encode()
        assert stream.feed(raw[:2 + cut]) + stream.feed(raw[2 + cut:]) + stream.end() == f"a {marker('secret', SECRET)} b".encode()


@pytest.mark.parametrize("text", ["the quick brown fox jumps over the lazy dog and then some more words follow here",
                                  "sha256:" + "ab12" * 16, "password: hunter2", "token = os.environ['TOKEN']",
                                  "abandon ability able about above absent absorb abstract absurd abuse access accident"])
def test_ordinary_text_is_left_alone(text):
    assert SecretScrubber().text(text) == text


def test_a_huge_line_is_scrubbed_whole_and_holds_nobody_up():
    rows = [{"id": n, "note": "x" * 30} for n in range(100_000)]
    for n in (0, 4_000, 77_777, 99_999):
        rows[n]["api_key"] = "sk-" + f"{n:05d}" * 5
    text = json.dumps(rows)
    lag = 0.0

    async def go():
        nonlocal lag
        work = asyncio.create_task(asyncio.to_thread(SecretScrubber([SECRET]).text, text))
        while not work.done():
            begin = time.monotonic()
            await asyncio.sleep(0.001)
            lag = max(lag, time.monotonic() - begin)
        return await work
    clean = asyncio.run(go())
    assert clean.count("[REDACTED:api_key:") == 4 and "sk-" not in clean
    assert len(json.loads(clean)) == 100_000 and lag < 0.2  # a cancel has 250 ms


def test_scrubbing_is_stable():
    scrubber = SecretScrubber([SECRET])
    once = scrubber.text("\n".join([*SEEDS.values(), SECRET]))
    assert scrubber.text(once) == once
