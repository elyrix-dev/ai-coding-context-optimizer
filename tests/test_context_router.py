"""Tests for universal recoverable context routing."""

from __future__ import annotations

import json

from acco.context_router import detect_context_kind, route_context
from acco.recovery import RecoveryStore


def _store(tmp_path, monkeypatch) -> RecoveryStore:
    """Create an isolated recovery store for one test."""
    monkeypatch.setenv("ACCO_STATE_DIR", str(tmp_path / "state"))
    return RecoveryStore(tmp_path)


def test_detect_context_kind_covers_structured_payloads():
    """Routing should distinguish common high-volume context shapes."""
    assert detect_context_kind('{"items":[1,2,3]}') == "json"
    assert detect_context_kind("<html><body><button>Save</button></body></html>") == "html"
    assert detect_context_kind("a,b\n1,2\n3,4\n5,6\n") == "table"
    assert detect_context_kind("INFO start\nWARN slow\nERROR failed\nINFO end\n") == "log"
    assert detect_context_kind("src/a.py:1:x\nsrc/b.py:2:y\nsrc/c.py:3:z\nsrc/d.py:4:q\n") == "search-results"


def test_large_json_is_compacted_and_exactly_recoverable(tmp_path, monkeypatch):
    """A lossy JSON view must expose a handle that restores exact input bytes."""
    payload = {
        "items": [
            {"id": index, "name": f"entry-{index}", "detail": "noise " * 20}
            for index in range(120)
        ]
    }
    text = json.dumps(payload, indent=2)
    store = _store(tmp_path, monkeypatch)
    result = route_context(
        text,
        query="entry-77",
        recovery=store,
        min_reduction=0.05,
    )

    assert result.kind == "json"
    assert result.changed is True
    assert result.recovery_handle is not None
    assert result.output_tokens < result.original_tokens
    assert "entry-77" in result.text
    assert store.get(result.recovery_handle).payload.decode() == text


def test_log_router_keeps_failure_and_query_evidence(tmp_path, monkeypatch):
    """Log focusing should retain critical diagnostics and user-focused lines."""
    lines = [f"INFO worker={index} healthy" for index in range(220)]
    lines[130] = "WARN checkout latency high"
    lines[170] = "ERROR checkout request failed id=abc"
    text = "\n".join(lines) + "\n"
    result = route_context(
        text,
        query="checkout",
        recovery=_store(tmp_path, monkeypatch),
        max_lines=60,
        min_reduction=0.05,
    )

    assert result.kind == "log"
    assert result.changed is True
    assert "WARN checkout latency high" in result.text
    assert "ERROR checkout request failed id=abc" in result.text
    assert result.recovery_handle


def test_unprofitable_transform_keeps_original_without_handle(tmp_path, monkeypatch):
    """Small payloads should remain byte-for-byte unchanged."""
    text = '{"ok":true}'
    result = route_context(
        text,
        query="ok",
        recovery=_store(tmp_path, monkeypatch),
        min_reduction=0.20,
    )

    assert result.changed is False
    assert result.text == text
    assert result.recovery_handle is None


def test_common_query_cannot_crowd_out_late_diagnostics(tmp_path):
    """Scan all rows for mandatory evidence before filling the sample budget."""
    for kind in ("log", "table"):
        lines = [f"INFO common worker {i} healthy" for i in range(220)]
        lines[140] = "WARN retry scheduled job_140"
        lines[180] = "ERROR unexpected job_180"
        if kind == "table":
            lines = ["id,state"] + [f"{i},{line}" for i, line in enumerate(lines)]
        raw = "\n".join(lines)
        result = route_context(raw, query="common", recovery=RecoveryStore(tmp_path), max_lines=30)
        assert result.kind == kind
        assert result.changed
        assert "job_140" in result.text and "job_180" in result.text
        assert result.text.index("job_140") < result.text.index("job_180")


def test_diagnostics_over_budget_pass_through(tmp_path):
    """Do not hide evidence when a selective view cannot fit it all."""
    raw = "\n".join(f"ERROR unique {i}" for i in range(180))
    store = RecoveryStore(tmp_path)
    result = route_context(raw, recovery=store, max_lines=25)
    assert not result.changed and result.text == raw
    assert not store.path.exists()


def test_nested_json_failures_survive_wide_and_deep_sampling(tmp_path):
    """Queries, field hints and depth cutoffs cannot displace failed records."""
    from acco.output import process_output

    rows = [{"id": i, "value": "common " * 12} for i in range(210)]
    for i, field in enumerate([{"status": "error"}, {"success": False}, {"http_status": 503}], 121):
        rows[i] = {"id": i, "nested": [{"response": {"validation": field}}], "proof": f"proof-{i}"}
    data = {f"field-{i}": "noise" for i in range(24)}
    data["last"] = rows
    text = json.dumps(data, indent=2)
    store = RecoveryStore(tmp_path)
    routed = route_context(text, query="common", recovery=store)
    pipeline = process_output(text, "export-records", exit_code=0)
    assert pipeline.compressed and routed.changed
    for delivered in [pipeline.text, routed.text]:
        for i in range(121, 124):
            assert f"proof-{i}" in delivered
    assert store.get(routed.recovery_handle).payload.decode() == text
    selective = routed.metadata["typed_recovery_handle"]
    assert store.select(selective, pointer="/last/123/proof")["value"] == "proof-123"


def test_invalid_or_ambiguous_json_does_not_change(tmp_path):
    """Non-finite, repeated and reserved values must not silently change meaning."""
    for field in ('"id":1,"id":2', '"n":NaN', '"x":0.1234567890123456789', '"_acco":true'):
        text = "{" + field + ', "rows":' + json.dumps(list(range(900))) + "}"
        store = RecoveryStore(tmp_path)
        result = route_context(text, recovery=store)
        assert not result.changed and result.text == text
        assert not store.path.exists()


def test_net_savings_gate_includes_recovery_before_writing(tmp_path):
    """A marker may erase a marginal gain or disqualify an optional typed view."""
    from acco.estimate import estimate_tokens
    from acco.recovery import recovery_handle

    store = RecoveryStore(tmp_path)
    text = json.dumps([{"i": i} for i in range(90)])
    sample = route_context(text, recovery=RecoveryStore(tmp_path / "control"))
    view = sample.text.split("\n[acco recovery:")[0]
    byte_view = view + f"\n[acco recovery: {recovery_handle(b'')}]\n"
    original = estimate_tokens(text)
    byte_ratio = 1 - estimate_tokens(byte_view) / original
    raw_ratio = 1 - estimate_tokens(view) / original
    full_ratio = 1 - sample.output_tokens / original
    assert full_ratio < byte_ratio < raw_ratio
    refused = route_context(text, recovery=store, min_reduction=(raw_ratio + byte_ratio) / 2)
    assert not refused.changed and not store.path.exists()
    byte_only = route_context(text, recovery=store, min_reduction=(full_ratio + byte_ratio) / 2)
    assert byte_only.changed and byte_only.recovery_handle
    assert "typed_recovery_handle" not in byte_only.metadata
    assert store.get(byte_only.recovery_handle).payload.decode() == text


def test_browser_router_honors_net_floor(tmp_path):
    """Browser specialization must not bypass the caller's saving threshold."""
    text = "<html><body>" + "".join(f"<p>item {i}</p>" for i in range(300)) + "</body></html>"
    store = RecoveryStore(tmp_path)
    result = route_context(text, recovery=store, max_lines=25, min_reduction=0.999)
    assert not result.changed and not store.path.exists()
    assert result.text == text


def test_parser_recursion_limit_keeps_the_complete_input(tmp_path, monkeypatch):
    """Simulate a parser depth limit consistently across Python versions and OS stacks."""
    from acco.browser_context import compress_browser_payload
    from acco.output import OutputPipeline, SafetyClass

    text = json.dumps([{"details": list(range(1500))}], indent=2)
    store = _store(tmp_path, monkeypatch)
    loads = json.loads

    def depth_limited_loads(value, *args, **kwargs):
        """Refuse the tool result without touching unrelated JSON reads."""
        if value == text:
            raise RecursionError("maximum JSON nesting depth exceeded")
        return loads(value, *args, **kwargs)

    monkeypatch.setattr(json, "loads", depth_limited_loads)
    routed = route_context(text, recovery=store)
    assert not routed.changed and routed.text == text
    output = OutputPipeline().process(text, "list-records")
    assert not output.compressed and output.text == text
    assert output.safety_class == SafetyClass.S0_EXACT
    for hint in ("auto", "json"):
        browser = compress_browser_payload(text, recovery=store, format_hint=hint)
        assert not browser.changed and browser.text == text
    assert not store.path.exists()


def test_numeric_python_mapping_keys_do_not_break_diagnostic_checks():
    """The Python compactor should handle the same key coercion as JSON serialization."""
    from acco.context_router import compact_json_value

    rows = [{42: {"ok": i != 12, "index": i}} for i in range(24)]
    result = compact_json_value(rows)
    assert json.loads(json.dumps(result)) == compact_json_value(json.loads(json.dumps(rows)))
