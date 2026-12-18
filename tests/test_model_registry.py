"""MODEL-01: content-addressed weight registry and cancel-safe local serving."""

import asyncio
import time

import pytest
from praxis.executors.outcomes import OutcomeStatus
from praxis.executors.protocol import ExecutionRequest
from praxis.kernel.spec import ProcessSpec
from praxis.workspaces.local import LocalWorkspaces

from praxis_harness.executor import AgentExecutor
from praxis_harness.fence import Fence
from praxis_harness.providers.registry import ProviderConfig
from techne.cli import main
from techne.contract import ContractError
from techne.weights.manifest import load
from techne.weights.registry import Registry
from techne.weights.server import InferenceServer, build_backend

from asgi_server import serving
from conftest import requires_bwrap
from model_fixtures import write_model


def test_a_single_corrupted_byte_fails_the_startup_check_with_the_exact_digests(tmp_path, capsys):
    manifest, weight = write_model(tmp_path, script=[{"text": "hello"}] * 50)
    assert main(["model", "check", "--registry", str(tmp_path)]) == 0
    expected = load(manifest).weights[0].sha256
    raw = bytearray(weight.read_bytes())
    raw[len(raw) // 2] ^= 0x01                                    # one bit of one byte
    weight.write_bytes(bytes(raw))
    capsys.readouterr()
    assert main(["model", "check", "--registry", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    import hashlib
    actual = hashlib.sha256(bytes(raw)).hexdigest()
    assert "weight_hash_mismatch" in err and f"expected sha256={expected}" in err and f"actual   sha256={actual}" in err
    with pytest.raises(ContractError) as caught:
        build_backend(Registry.open(tmp_path).get("ref-chat"))    # serving refuses too
    assert caught.value.code == "weight_hash_mismatch"
    weight.unlink()
    assert main(["model", "check", "--registry", str(tmp_path)]) == 1
    with pytest.raises(ContractError) as caught:
        Registry.open(tmp_path).verified("ref-chat")
    assert caught.value.code == "model_unavailable"


@pytest.mark.parametrize("edit, code", [
    (lambda s: s.replace('path = "ref-chat.weights.jsonl"', 'path = "https://hf.co/x.gguf"'), "model_unavailable"),
    (lambda s: s.replace('path = "ref-chat.weights.jsonl"', 'path = "../elsewhere.gguf"'), "invalid_model_manifest"),
    (lambda s: s + "\nauto_download = true\n", "invalid_model_manifest"),
    (lambda s: s.replace('scheme = "none"', 'scheme = "mystery"'), "invalid_model_manifest"),
])
def test_the_manifest_schema_is_closed_and_never_points_at_a_download(tmp_path, edit, code):
    manifest, _ = write_model(tmp_path, script=[{"text": "x"}])
    manifest.write_text(edit(manifest.read_text()))
    with pytest.raises(ContractError) as caught:
        load(manifest)
    assert caught.value.code == code


def harness_run(tmp_path, url):
    workspaces = LocalWorkspaces(tmp_path / "ws")
    handle = workspaces.create("p")
    path = workspaces.path_for(handle, "p")
    provider = ProviderConfig("local", "openai_chat", base_url=url + "/v1", max_tokens_field="max_tokens")
    model = provider.build("ref-chat")
    executor = AgentExecutor(workspaces, Fence(1), lambda request: model)
    request = ExecutionRequest("p", "a", ProcessSpec("work locally", "harness"), handle.workspace_id, path)
    return executor, request, path


@requires_bwrap
def test_hard_cancel_aborts_a_local_generation_and_frees_the_slot_within_250ms(tmp_path):
    manifest, _ = write_model(tmp_path / "models", script=[{"text": "token " * 2000}], delay_ms=5, slots=1)
    loaded = Registry.open(tmp_path / "models").verified("ref-chat")
    server = InferenceServer(loaded, build_backend(loaded))

    async def go():
        async with serving(server) as url:
            executor, request, _ = harness_run(tmp_path, url)
            assert (await executor.start(request)).applied
            while server.busy == 0:
                await asyncio.sleep(0.002)
            await asyncio.sleep(0.1)                                # mid-stream
            started = time.monotonic()
            control = await executor.cancel("a")
            while server.busy:
                await asyncio.sleep(0.001)
            freed = server.released[-1] - started
            outcome = await executor.collect_result("a")
            return control, outcome, freed
    control, outcome, freed = asyncio.run(go())
    assert control.applied and outcome.status == OutcomeStatus.CANCELLED
    assert 0 <= freed < 0.25, freed


@requires_bwrap
def test_ten_turns_reuse_the_prompt_cache_prefix_above_85_percent(tmp_path):
    script = [{"tool_calls": [{"name": "workspace_fs", "arguments": {"op": "write", "path": f"n{i}.md", "content": "x"}}]}
              for i in range(9)] + [{"text": "nine notes written"}]
    write_model(tmp_path / "models", script=script)
    loaded = Registry.open(tmp_path / "models").verified("ref-chat")
    server = InferenceServer(loaded, build_backend(loaded))

    async def go():
        async with serving(server) as url:
            executor, request, path = harness_run(tmp_path, url)
            await executor.start(request)
            return await executor.collect_result("a"), executor.usage["a"], path
    outcome, turns, path = asyncio.run(go())
    assert outcome.status == OutcomeStatus.COMPLETED and outcome.stdout == "nine notes written"
    assert len(turns) == 10 and len(list(path.glob("n*.md"))) == 9
    later = turns[1:]
    read = sum(t["cache_read_input_tokens"] for t in later)
    total = sum(t["input_tokens"] + t["cache_read_input_tokens"] for t in later)
    assert read / total >= 0.85, read / total
