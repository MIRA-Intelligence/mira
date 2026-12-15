"""Only real, intact and still-visible text reads can be reused."""

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from mira_engine.agent import guard_context
from mira_engine.agent.guard_context import ReadContext
from mira_engine.agent.tools.filesystem import ReadFileTool
from mira_engine.agent.tools.registry import ToolRegistry


@pytest.fixture
def note(tmp_path: Path) -> Path:
    path = tmp_path / "note.txt"
    path.write_text("".join(f"{i}: {'abc' * 100}\n" for i in range(10)), encoding="utf-8")
    return path


def _message(call_id: str, content: object) -> dict:
    return {"role": "tool", "name": "read_file", "tool_call_id": call_id, "content": content}


async def _read(context: ReadContext, note: Path, call_id: str, **kwargs) -> tuple[dict, str | None]:
    args = {"path": note.name, **kwargs}
    result = await ReadFileTool(workspace=note.parent).execute(**args)
    signal = context.observe(call_id, "read_file", args, result, workspace=note.parent)
    return _message(call_id, result), signal


@pytest.mark.parametrize("single_line", [False, True])
async def test_only_the_model_copy_reuses_a_real_repeat(note, single_line):
    if single_line:
        note.write_text("single-line " * 100)
    args = {"path": note.name} if single_line else {"path": note.name, "offset": 1, "limit": 10}
    context = ReadContext()
    tool = ReadFileTool(workspace=note.parent, allowed_dir=note.parent)
    registry = ToolRegistry()
    registry.register(tool)
    messages = [{"role": "user", "content": "read"}]
    with patch.object(tool, "_read_sync", wraps=tool._read_sync) as read:
        for call_id in ("first", "repeat"):
            result = await registry.execute("read_file", args)
            context.observe(call_id, "read_file", args, result, workspace=note.parent)
            messages.append(_message(call_id, result))
        assert read.call_count == 2

    original = json.dumps(messages)
    projected = context.project(messages)
    assert projected is not messages
    assert projected[0] is messages[0] and projected[1] is messages[1]
    assert projected[2] is not messages[2]
    assert "earlier read_file" in projected[2]["content"]
    assert len(projected[2]["content"]) < len(result)
    assert projected[2] == _message("repeat", projected[2]["content"])
    assert messages[1]["content"] == messages[2]["content"] == str(result)
    assert json.dumps(messages) == original and json.loads(original) == messages
    assert context.project(messages) == projected


async def test_trim_compaction_and_changed_messages_require_a_visible_anchor(note):
    context = ReadContext()
    a, _ = await _read(context, note, "a")
    b, _ = await _read(context, note, "b")
    c, _ = await _read(context, note, "c")
    compact = {**a, "content": a["content"][:700] + "[... compacted ...]" + a["content"][-500:]}
    for messages in (
        [b], [compact, b], [a, {**b, "content": "[read_file result omitted from context]"}],
        [{**a, "name": "other"}, b], [{**a, "role": "user"}, b],
        [{**a, "tool_call_id": "unknown"}, b], [a, a],
    ):
        assert context.project(messages) is messages
    # Once a is gone, b must be left whole and can anchor c. No marker chains.
    projected = context.project([compact, b, c])
    assert projected[1] is b
    assert "earlier read_file" in projected[2]["content"]


@pytest.mark.parametrize("change", ["mtime", "size", "replace", "delete", "retarget"])
async def test_recheck_version_and_real_path_at_projection(note, change):
    context = ReadContext()
    link = note.with_name("link")
    link.symlink_to(note)
    a, _ = await _read(context, link, "a")
    b, _ = await _read(context, link, "b")
    pair = [a, b]
    assert context.project(pair) is not pair
    info = note.stat()
    if change == "mtime":
        os.utime(note, ns=(info.st_atime_ns, info.st_mtime_ns + 2_000_000_000))
    elif change == "size":
        note.write_text("changed")
        os.utime(note, ns=(info.st_atime_ns, info.st_mtime_ns))
    elif change == "replace":
        other = note.with_name("other")
        other.write_bytes(note.read_bytes())
        os.utime(other, ns=(info.st_atime_ns, info.st_mtime_ns))
        other.replace(note)
    elif change == "delete":
        note.unlink()
    else:
        other = note.with_name("other")
        other.write_bytes(note.read_bytes())
        link.unlink()
        link.symlink_to(other)
    assert context.project(pair) is pair
    c, signal = await _read(context, link, "c")
    assert signal is None
    messages = [a, c]
    assert context.project(messages) is messages


@pytest.mark.parametrize("tool", ["edit_file", "write_file", "exec", "unknown_tool"])
async def test_potential_mutation_is_a_barrier_even_with_identical_bytes(note, tool):
    context = ReadContext()
    a, _ = await _read(context, note, "a")
    context.observe("mutation", tool, {"path": note.name}, "ok", workspace=note.parent)
    b, signal = await _read(context, note, "b")
    assert signal is None
    messages = [a, b]
    assert context.project(messages) is messages


async def test_ranges_are_shadow_only_and_use_actual_lines(note):
    context = ReadContext()
    a, _ = await _read(context, note, "a", offset=2, limit=3)
    b, covered = await _read(context, note, "b", offset=3, limit=2)
    c, overlap = await _read(context, note, "c", offset=4, limit=3)
    d, disjoint = await _read(context, note, "d", offset=7, limit=30)
    e, repeat = await _read(context, note, "e", offset=7, limit=30)
    assert (covered, overlap, disjoint, repeat) == (
        "read_covered", "read_overlap", None, "read_covered",
    )
    messages = [a, b, c, d, e]
    assert context.project(messages) is messages


async def test_unterminated_last_line_does_not_make_a_page_complete(note):
    note.write_text("first" * 100 + "\nlast")
    context = ReadContext()
    a, _ = await _read(context, note, "a", limit=1)
    b, _ = await _read(context, note, "b", limit=1)
    messages = [a, b]
    assert context.project(messages) is messages


async def test_matching_text_with_different_path_limit_or_filter_is_not_reused(note):
    context = ReadContext()
    a, _ = await _read(context, note, "a")
    b, _ = await _read(context, note, "b", path=str(note))
    c, _ = await _read(context, note, "c", limit=100)
    d, signal = await _read(context, note, "d", filter="anything")
    assert signal is None
    assert a["content"] == b["content"] == c["content"] == d["content"]
    messages = [a, b, c, d]
    assert context.project(messages) is messages


@pytest.mark.parametrize(
    "data,vision",
    [
        (b"", True), (b"a\x00b", True), (b"\xff\xfe", True),
        (b"\x89PNG\r\n\x1a\nfake", True), (b"\x89PNG\r\n\x1a\nfake", False),
        (b"x" * 300, True), (b"x" * 300 + b"\n", True), (b"1234567\n" * 50, True),
    ],
)
async def test_empty_binary_image_and_truncated_results_are_not_observed(note, data, vision):
    note.write_bytes(data)
    tool = ReadFileTool(workspace=note.parent, supports_vision=vision)
    tool._MAX_CHARS = 120
    tool._MAX_LINE_BYTES = 80
    context = ReadContext()
    args = {"path": note.name}
    messages = []
    for call_id in ("a", "b"):
        result = await tool.execute(**args)
        assert context.observe(call_id, "read_file", args, result, workspace=note.parent) is None
        messages.append(_message(call_id, result))
    assert context.project(messages) is messages


async def test_denied_or_synthetic_results_are_never_eligible(note):
    context = ReadContext()
    args = {"path": str(note)}
    a, _ = await _read(context, note, "a", **args)
    denied = await ReadFileTool(allowed_dir=note.parent / "locked").execute(**args)
    assert "outside allowed" in denied
    messages = [a]
    for call_id, result in (("b", denied), ("c", str(a["content"])), ("d", a["content"])):
        assert context.observe(call_id, "read_file", args, result, workspace=None) is None
        messages.append(_message(call_id, result))
    assert context.project(messages) is messages


async def test_change_during_read_does_not_bind_stale_text_to_a_new_version(note, monkeypatch):
    context = ReadContext()
    tool = ReadFileTool(workspace=note.parent)
    original = tool._read_bounded_line
    before = note.stat()

    def change_once(handle, **kwargs):
        line = original(handle, **kwargs)
        os.utime(note, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))
        monkeypatch.setattr(tool, "_read_bounded_line", original)
        return line

    monkeypatch.setattr(tool, "_read_bounded_line", change_once)
    args = {"path": note.name}
    result = await tool.execute(**args)
    context.observe("a", "read_file", args, result, workspace=note.parent)
    b, signal = await _read(context, note, "b")
    assert signal is None and b["content"] == result
    messages = [_message("a", result), b]
    assert context.project(messages) is messages


async def test_bounded_history_drops_old_anchors(note, monkeypatch):
    monkeypatch.setattr(guard_context, "_MAX_READS", 2)
    context = ReadContext()
    a, _ = await _read(context, note, "a")
    b, _ = await _read(context, note, "b")
    c, _ = await _read(context, note, "c")
    projected = context.project([a, b, c])
    assert projected[0] is a and projected[1] is b
    assert "earlier read_file" in projected[2]["content"]


async def test_independent_concurrent_runs_with_the_same_call_ids(note):
    async def run():
        context = ReadContext()
        a, first = await _read(context, note, "a")
        b, second = await _read(context, note, "b")
        assert first is None and second == "read_covered"
        return context, [a, b]

    (left, left_messages), (right, right_messages) = await asyncio.gather(run(), run())
    assert left.project(left_messages) is not left_messages
    assert right.project(right_messages) is not right_messages
    assert left.project(right_messages) is right_messages
    assert right.project(left_messages) is left_messages
