"""TECHNE-201: a frozen head."""

import asyncio
import time

import pytest

from praxis_harness.model import ModelTurn, ScriptedModel, ToolCall
from praxis_harness.prefix import PrefixMutationError, canonical, freeze_head
from praxis_harness.tools import TOOL_SCHEMAS

from conftest import requires_bwrap
from test_executor import setup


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
