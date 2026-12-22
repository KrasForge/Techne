import pytest

from praxis_harness.prefix import PrefixGuard, PrefixMutationError, canonical


def test_canonical_is_key_order_independent():
    assert canonical({"b": 1, "a": [2, {"d": 1, "c": 0}]}) == canonical({"a": [2, {"c": 0, "d": 1}], "b": 1})


def test_appending_passes_and_moving_cache_markers_is_not_a_mutation():
    guard = PrefixGuard()
    head = {"system": "S", "tools": [{"name": "t"}]}
    guard.check(head, [{"role": "user", "content": [{"text": "a", "cache_control": {"type": "ephemeral"}}]}])
    first = guard.prefix_sha256
    guard.check(head, [{"role": "user", "content": [{"text": "a"}]},
                       {"role": "assistant", "content": "b"},
                       {"role": "user", "content": [{"text": "c", "cache_control": {"type": "ephemeral"}}]}])
    assert guard.prefix_sha256 == first and len(first) == 64


@pytest.mark.parametrize("change", ["head", "message", "truncate"])
def test_any_change_before_the_boundary_fails_closed(change):
    guard = PrefixGuard()
    head = {"system": "S", "tools": [{"name": "t"}]}
    messages = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]
    guard.check(head, messages)
    if change == "head":
        head = {"system": "S", "tools": [{"name": "t", "description": "new"}]}
    elif change == "message":
        messages = [{"role": "user", "content": "a (clock 12:01)"}, messages[1], {"role": "user", "content": "c"}]
    else:
        messages = messages[:1]
    with pytest.raises(PrefixMutationError):
        guard.check(head, messages)
