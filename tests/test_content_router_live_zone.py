"""Regression tests for generic payload routing and cache-preserving live zones."""

from __future__ import annotations

import json

from acco.output import OutputPipeline
from acco.provider_transform import transform_provider_request


def test_json_payload_preserves_anomaly_outside_edges():
    """Large JSON arrays retain diagnostic records even when they are deep inside."""
    rows = [{"id": index, "status": "ok", "value": "x" * 40} for index in range(80)]
    rows[41] = {"id": 41, "status": "error", "error": "rare failure marker"}
    raw = json.dumps(rows, indent=2)

    result = OutputPipeline().process(raw, "unknown-tool")

    assert result.compressed is True
    assert result.processor == "payload-json"
    assert "rare failure marker" in result.text
    assert "_acco_omitted_items" in result.text


def test_delimited_payload_routes_without_command_specific_knowledge():
    """Unknown CSV-like tool output gets bounded by payload shape."""
    lines = ["id,status,value"]
    lines.extend(f"{i},ok,{'x' * 40}" for i in range(100))
    lines[55] = "54,error,rare failure marker"
    raw = "\n".join(lines) + "\n"

    result = OutputPipeline().process(raw, "custom-agent-tool")

    assert result.compressed is True
    assert result.processor == "payload-delimited"
    assert "rare failure marker" in result.text
    assert "row(s) omitted" in result.text


def test_live_zone_leaves_cache_hot_openai_history_byte_identical(tmp_path, monkeypatch):
    """Repeated raw history must reproduce the exact provider-visible prefix."""
    monkeypatch.setenv("ACCO_STATE_DIR", str(tmp_path / "state"))
    root = tmp_path / "repo"
    root.mkdir()
    old_output = "\n".join(f"old {i} {'x' * 80}" for i in range(180))
    first = {
        "model": "gpt-test",
        "input": [
            {"type": "function_call_output", "call_id": "old", "output": old_output},
            {"role": "user", "content": "first task"},
        ],
    }

    first_result = transform_provider_request(
        root,
        "openai",
        first,
        request_path="/v1/responses",
        compress_schemas=False,
        deduplicate_history=False,
        tool_result_min_tokens=100,
        prefix_tracking=True,
        live_zone=True,
    )
    first_visible_output = first_result.body["input"][0]["output"]
    assert first_visible_output != old_output

    new_output = "\n".join(f"new {i} {'y' * 80}" for i in range(180))
    second = {
        "model": "gpt-test",
        "input": [
            {"type": "function_call_output", "call_id": "old", "output": old_output},
            {"role": "user", "content": "first task"},
            {"type": "function_call_output", "call_id": "new", "output": new_output},
            {"role": "user", "content": "second task"},
        ],
    }

    second_result = transform_provider_request(
        root,
        "openai",
        second,
        request_path="/v1/responses",
        compress_schemas=False,
        deduplicate_history=True,
        tool_result_min_tokens=100,
        prefix_tracking=True,
        live_zone=True,
    )

    assert second_result.body["input"][0]["output"] == first_visible_output
    assert second_result.body["input"][2]["output"] != new_output
    assert second_result.deduplicated_segments == 0
    assert second_result.prefix.reused is True


def test_warm_history_dedup_is_stable_and_includes_new_copies(tmp_path):
    """Repeated history must keep the original prefix and deduplicate new copies."""
    from acco.recovery import RecoveryStore

    raw = "repeated payload " * 480
    items = [
        {"type": "function_call_output", "call_id": str(i), "output": raw}
        for i in range(3)
    ]
    first = {"input": [*items[:2], {"role": "user", "content": "first"}]}
    second = {"input": [*first["input"], items[2], {"role": "user", "content": "next"}]}
    before = json.dumps(second)
    cold = transform_provider_request(tmp_path, "openai", first)
    warm = transform_provider_request(tmp_path, "openai", second)
    replay = transform_provider_request(tmp_path, "openai", second)

    assert cold.deduplicated_segments == 1
    assert warm.deduplicated_segments == replay.deduplicated_segments == 2
    assert warm.prefix.reuse_mode == "extended"
    assert replay.prefix.reuse_mode == "exact"
    assert warm.body["input"][:3] == cold.body["input"]
    assert warm.body["input"][3]["output"] == cold.body["input"][1]["output"]
    assert warm.body == replay.body
    assert warm.output_tokens < warm.original_tokens // 2
    assert json.dumps(second) == before
    assert RecoveryStore(tmp_path).get(warm.recovery_handles[0]).payload.decode() == raw


def test_source_recovery_and_failed_results_survive_both_provider_passes(tmp_path):
    """Named file reads and error results remain directly readable on repeated turns."""
    raw = "\n".join(f"row {i} " + "x" * 75 for i in range(300))
    use = {"type": "tool_use", "name": "Read", "id": "r"}
    body = {"messages": [
        {"role": "assistant", "content": [use]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "r", "content": raw},
            {"type": "tool_result", "tool_use_id": "f", "is_error": True, "content": raw},
            {"type": "tool_result", "tool_use_id": "s", "content": [
                {"type": "text", "text": raw}, {"type": "image", "source": "opaque"},
            ]},
            {"type": "text", "text": raw},
        ]},
    ]}
    result = transform_provider_request(tmp_path, "anthropic", body)
    assert result.transformed_segments == 1
    assert result.deduplicated_segments == 0
    content = result.body["messages"][1]["content"]
    assert content[:2] == body["messages"][1]["content"][:2]
    assert content[2]["content"][0]["text"] != raw
    assert content[2]["content"][1]["source"] == "opaque"
    assert content[3]["text"] == raw
    # ACCO already owns this stored view. A second adapter must not clip it again.
    replay = transform_provider_request(tmp_path, "anthropic", result.body)
    assert not replay.changed
    assert replay.body == result.body


def test_explicit_read_tools_are_protected_across_request_shapes(tmp_path):
    """Each API shape keeps exact edit and recovery evidence, including duplicates."""
    raw = "\n".join(f"line {i} " + "y" * 55 for i in range(240))
    chat = {"messages": [
        {"role": "assistant", "tool_calls": [{"id": "c", "function": {"name": "read_file"}}]},
        {"role": "tool", "tool_call_id": "c", "content": raw},
        {"role": "tool", "name": "mcp__acco__recover_context", "content": raw},
    ]}
    responses = {"input": [
        {"type": "function_call", "name": "read_range", "call_id": "r"},
        {"type": "function_call_output", "call_id": "r", "output": raw},
        {"type": "function_call_output", "call_id": "f", "status": "failed", "output": raw},
    ]}
    gemini = {"contents": [{"parts": [
        {"functionResponse": {"name": "read_file", "response": {"text": raw}}},
        {"functionResponse": {"name": "test", "response": {"error": raw}}},
    ]}]}
    for provider, body in (("openai", chat), ("openai", responses), ("gemini", gemini)):
        result = transform_provider_request(tmp_path, provider, body)
        assert not result.changed
        assert result.body == body
        assert not result.recovery_handles


def test_repeated_python_objects_keep_one_visible_result(tmp_path):
    """JSON serialization must break aliases before replacing later occurrences."""
    output = {"role": "tool", "content": "distinct data " * 400}
    body = {"messages": [output, output, output]}
    result = transform_provider_request(tmp_path, "openai", body, compress_tool_results=False)
    assert result.body["messages"][0] == output
    assert result.deduplicated_segments == 2
    assert result.body["messages"][1]["content"] != output["content"]
    assert result.body["messages"][1] == result.body["messages"][2]


def test_shell_recovery_content_stays_exact_at_provider_boundary(tmp_path):
    """Protect an explicit recovery command even when sent via a shell tool."""
    raw = "\n".join(f"line {i} " + "y" * 55 for i in range(240))
    arguments = json.dumps({"cmd": "acco recover tsr_" + "a" * 32})
    body = {"input": [
        {"type": "function_call", "name": "exec_command", "call_id": "r", "arguments": arguments},
        {"type": "function_call_output", "call_id": "r", "output": raw},
    ]}
    result = transform_provider_request(tmp_path, "openai", body)
    assert not result.changed and result.body == body
