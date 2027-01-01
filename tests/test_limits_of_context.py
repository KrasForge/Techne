"""TECHNE-201 and TECHNE-202: a frozen head, and tool results that never take more than 2 KiB."""

import asyncio
import json
import random
import sys
import time
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from praxis_harness.fence import Fence
from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall
from praxis_harness.prefix import PrefixMutationError, canonical, freeze_head
from praxis_harness.sandbox import Sandbox
from praxis_harness import skeleton
from praxis_harness.skeleton import SkeletonError, skeletonize
from praxis_harness.spill import SPILL_BYTES, SpillError, prune, read_slice, size, spill
from praxis_harness.tools import TOOL_SCHEMAS, ToolError, WorkspaceTools

from conftest import requires_bwrap
from test_executor import setup

SCHEMA = json.loads((Path(__file__).parents[1] / "schemas" / "techne.spill-digest-v1.json").read_text())


def whole(workspace, uri):
    """Follow ``next`` to the end, like a model that reads everything."""
    parts = []
    while uri:
        part = read_slice(workspace, uri)
        assert size(part) <= SPILL_BYTES
        parts.append(part["content"])
        uri = part["next"]
    return "".join(parts)


def test_a_timestamp_or_an_unsorted_schema_in_the_head_is_an_error():
    now = 1_790_000_000.0
    assert freeze_head("You are an agent. Praxis of 2019-01-01.", TOOL_SCHEMAS, now)
    stamp = time.strftime("%Y-%m-%dT%H:%M", time.gmtime(now))
    for system, tools, where in ((f"Now: {stamp}", TOOL_SCHEMAS, "system_timestamp"),
                                 (f"Now: {int(now)}", TOOL_SCHEMAS, "system_timestamp"),
                                 ("x", TOOL_SCHEMAS[::-1], "tools_not_canonical"),
                                 ("x", [dict(reversed(TOOL_SCHEMAS[0].items())), *TOOL_SCHEMAS[1:]], "tools_not_canonical")):
        with pytest.raises(PrefixMutationError) as caught:
            freeze_head(system, tools, now)
        assert caught.value.where.startswith(where)


@requires_bwrap
def test_the_head_stays_byte_identical_for_20_turns(tmp_path):
    heads = []

    class Recording(ScriptedModel):
        async def complete(self, system, tools, messages):
            heads.append(canonical([system, tools]))
            return await super().complete(system, tools, messages)
    turns = [ModelTurn(tool_calls=(ToolCall(f"c{n}", "workspace_fs", {"op": "write", "path": f"{n}", "content": "x"}),))
             for n in range(19)]
    executor, request, _, _ = setup(tmp_path, Recording([*turns, ModelTurn(text="done")]))

    async def go():
        assert (await executor.start(request)).applied
        return await executor.collect_result("a")
    assert asyncio.run(go()).stdout == "done"
    assert len(heads) == 20 and len(set(heads)) == 1


@requires_bwrap
@pytest.mark.parametrize("kind", ["log", "one-line-json", "stderr"])
def test_five_megabytes_of_output_cost_2_kib_and_stay_readable(tmp_path, kind):
    if kind == "one-line-json":
        source = json.dumps([{"id": n, "name": f"row ü {n}"} for n in range(170_000)], ensure_ascii=False)
    else:
        source = "".join(f"step {n} ok, {n * 7} bytes ü\n" if n != 77_777 else "step 77777 ERROR: disk full\n"
                         for n in range(180_000))
    assert len(source.encode()) > 5_000_000
    (tmp_path / "big.out").write_text(source)
    saved = []
    tools = WorkspaceTools(tmp_path, Sandbox(tmp_path), Fence(1), saved=saved.append)
    command = "cat big.out" + (" >&2" if kind == "stderr" else "")
    raw = asyncio.run(tools.call("workspace_exec", {"argv": ["sh", "-c", command]}))
    assert len(raw.encode()) <= SPILL_BYTES
    handle = json.loads(raw)["stderr" if kind == "stderr" else "stdout"]
    Draft202012Validator(SCHEMA).validate(handle)
    assert handle["byte_size"] == len(source.encode()) and sum(saved) > 4_900_000
    if kind != "one-line-json":
        assert handle["schema_summary"]["error_lines"] == [77_778]
        line = json.loads(asyncio.run(tools.call("read_artifact_slice", {"uri": handle["uri"] + "#lines=77778..77778"})))
        assert line["content"] == "step 77777 ERROR: disk full\n" and line["next"] is None
    lines, data, rng = source.splitlines(keepends=True), source.encode(), random.Random(7)
    for _ in range(100):  # any place, by byte and by line
        at = rng.randrange(len(data) - 1500)
        part = read_slice(tmp_path, f"{handle['uri']}#bytes={at}..{at + 1500}")
        assert size(part) <= SPILL_BYTES and part["content"][:20] in source
        if kind != "one-line-json":
            first = rng.randrange(1, len(lines) - 9)
            text = whole(tmp_path, f"{handle['uri']}#lines={first}..{first + 9}")
            assert text == "".join(lines[first - 1:first + 9])
    tail = len(data) - 40_000
    while data[tail] & 0xC0 == 0x80:
        tail += 1
    assert whole(tmp_path, f"{handle['uri']}#bytes={tail}..{len(data)}") == data[tail:].decode()


def test_reading_a_large_file_spills_too_and_code_is_previewed_as_its_skeleton(tmp_path):
    (tmp_path / "m.py").write_text("import os\n" + "".join(
        f"def f{n}(a: int) -> int:\n    b = a + {n}\n    c = b * 2\n    return c\n\n" for n in range(200)))
    tools = WorkspaceTools(tmp_path, None, Fence(1))

    def call(name, **arguments):
        raw = asyncio.run(tools.call(name, arguments))
        assert len(raw.encode()) <= SPILL_BYTES
        return json.loads(raw)
    content = call("workspace_fs", op="read", path="m.py")["content"]
    assert content["schema_summary"] == {"kind": "code", "language": "python", "lines": 1001}
    assert "def f3(a: int) -> int:" in content["head_preview"] and "c = b * 2" not in content["head_preview"]
    outline = call("workspace_fs", op="skeleton", path="m.py")["content"]
    assert "def f199" in whole(tmp_path, outline["uri"])
    with pytest.raises(ToolError, match="unsupported_language"):
        call("workspace_fs", op="skeleton", path=content["path"])


def test_a_missing_grammar_costs_the_outline_and_not_the_run(tmp_path, monkeypatch):
    skeleton._language.cache_clear()
    monkeypatch.setitem(sys.modules, "tree_sitter_java", None)  # importing it raises ImportError
    source = "class A {\n" + "  int field;\n" * 400 + "}\n"
    (tmp_path / "A.java").write_text(source)
    tools = WorkspaceTools(tmp_path, None, Fence(1))
    content = json.loads(asyncio.run(tools.call("workspace_fs", {"op": "read", "path": "A.java"})))["content"]
    assert content["head_preview"].startswith("class A {") and whole(tmp_path, content["uri"]) == source
    with pytest.raises(ToolError, match="skeleton_unavailable"):
        asyncio.run(tools.call("workspace_fs", {"op": "skeleton", "path": "A.java"}))


@pytest.mark.parametrize("language,source,keeps,cuts", [
    ("python", "class A:\n    x = 1\n    def f(self, a):\n        secret_step = a + 1\n        return secret_step\n", "def f(self, a):", "secret_step"),
    ("rust", "impl T {\n    pub fn f(&self) -> u8 {\n        let secret_step = 1;\n        secret_step\n    }\n}\n", "pub fn f(&self) -> u8", "secret_step"),
    ("c", "int f(int a) {\n    int secret_step = a;\n    return secret_step;\n}\n", "int f(int a)", "secret_step"),
    ("cpp", "class A { public: int f() const {\n int secret_step = 1;\n return secret_step; } };\n", "int f() const", "secret_step"),
    ("java", "class A {\n  int f(int a) {\n    int secretStep = a;\n    return secretStep;\n  }\n}\n", "int f(int a)", "secretStep"),
    ("solidity", "contract C {\n  uint public total;\n  receive() external payable {\n    uint secretStep = msg.value;\n    total += secretStep;\n  }\n}\n", "receive() external payable", "secretStep")])
def test_skeletons_keep_signatures_and_count_the_lines_they_cut(language, source, keeps, cuts):
    outline = skeletonize(source, language)
    assert keeps in outline and cuts not in outline and "2 lines" in outline
    with pytest.raises(SkeletonError, match="unsupported_language"):
        skeletonize(source, "cobol")


def test_slices_check_the_uri_the_range_and_the_bytes(tmp_path):
    handle = spill(tmp_path, Fence(1), "line\n" * 1000)
    for uri, code in (("artifact://../../etc/passwd", "invalid_artifact_uri"), (None, "invalid_artifact_uri"),
                      ("artifact://" + "0" * 64, "artifact_not_found"), (handle["uri"] + "#lines=0..4", "invalid_artifact_range"),
                      (handle["uri"] + "#lines=9..4", "invalid_artifact_range"), (handle["uri"] + "#bytes=5000..5001", "invalid_artifact_range")):
        with pytest.raises(SpillError, match=code):
            read_slice(tmp_path, uri)
    (tmp_path / handle["path"]).write_text("edited by a command")
    with pytest.raises(SpillError, match="artifact_integrity_failed"):
        read_slice(tmp_path, handle["uri"])


def test_pruning_drops_the_oldest_artifacts(tmp_path):
    import os
    paths = [tmp_path / spill(tmp_path, Fence(1), str(n) * 5000)["path"] for n in range(4)]
    for age, path in enumerate(reversed(paths)):
        os.utime(path, (1000 - age, 1000 - age))
    assert prune(tmp_path, 10_000) == 2 and [p.exists() for p in paths] == [False, False, True, True]
