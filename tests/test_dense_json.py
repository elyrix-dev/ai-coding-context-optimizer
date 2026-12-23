"""Complete record packing and hook safeguards for short, dense tool results."""

import json
import re

import pytest

from acco.hook import run_post
from acco.output import OutputPipeline, OutputPolicy, SafetyClass
from acco.output.json_records import pack_dense_json
from acco.output_store import retrieve
from acco.recovery import RecoveryStore


def _event(root, text, **kwargs):
    """Build a short shell event with no external commands."""
    return dict(
        cwd=str(root), tool_name="Bash", tool_input={"command": "list-items"},
        session_id="records",
        tool_response=dict(
            stdout=text, stderr="", isImage=False, interrupted=False, exit_code=0,
        ) | kwargs,
    )


def _records():
    """Include nested values, duplicate rows, negative outcomes and non-ASCII text."""
    rows = [
        {"record_identifier": i, "display_name": f"Élément {i}", "active": False,
         "status_code": 500 if i == 82 else 200, "tags": [None, "東京", 2.75]}
        for i in range(160)
    ]
    rows[53] = rows[52]
    return rows


@pytest.mark.parametrize("wrapped", [True, False])
def test_dense_payload_all_values_and_exact_bytes_survive(tmp_path, wrapped):
    """The model sees every row and either recovery command restores the original."""
    rows = _records()
    data = {"results": rows, "next": None} if wrapped else rows
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    code, response = run_post(_event(tmp_path, text))
    assert code == 0
    delivered = response["hookSpecificOutput"]["updatedToolOutput"]["stdout"]
    assert len(delivered) < len(text) * 0.65
    view = json.loads(delivered.splitlines()[0])
    if wrapped:
        assert view["next"] is None
        view = view["results"]
    assert view["_acco_columns"] == list(rows[0])
    decoded = [dict(zip(view["_acco_columns"], row, strict=True)) for row in view["_acco_rows"]]
    assert json.dumps(decoded) == json.dumps(rows)
    handle = re.search(r"tsr_[a-f0-9]{32}", delivered)[0]
    legacy = re.search(r"acco output ([a-f0-9]{32})", delivered)[1]
    assert retrieve(legacy) == text
    assert RecoveryStore(tmp_path).get(handle).payload == text.encode()


@pytest.mark.parametrize("row", [
    '{"id":0,"id":1}', '{"id":1.1234567890123456789}', '{"id":1e9999}',
    '{"id":NaN}', '{"_acco_columns":true}', '{"id":-0}', '{"id":"\\udc00"}',
])
def test_ambiguous_values_pass_through(row):
    """Do not silently round, merge or invent JSON fields."""
    text = "[" + ",".join([row] * 500) + "]"
    assert pack_dense_json(text) == text


def test_structural_only_skips_heterogeneous_records_and_malformed_output():
    """A low line count cannot enable ordinary clipping or abbreviated arrays."""
    rows = _records()
    rows[88]["unexpected"] = True
    for raw in [json.dumps(rows), json.dumps(rows)[:-1], "x" * 8000]:
        assert pack_dense_json(raw) == raw
    raw = json.dumps(_records())
    result = OutputPipeline().process(raw, "jq .", policy=OutputPolicy(structural_only=True))
    assert result.safety_class == SafetyClass.S2_STRUCTURAL_LOSSLESS
    assert not result.requires_recovery
    assert result.compressed


def test_dense_json_opt_out_and_failure_preservation(tmp_path, monkeypatch):
    """The opt-out and failed commands take precedence over record packing."""
    raw = json.dumps(_records())
    (tmp_path / ".acco.toml").write_text("[hooks]\ndense_json = false\n")
    assert run_post(_event(tmp_path, raw)) == (0, None)
    monkeypatch.setenv("ACCO_DENSE_JSON", "1")
    assert run_post(_event(tmp_path, raw, exit_code=1)) == (0, None)
    monkeypatch.setenv("ACCO_DENSE_JSON", "0")
    assert run_post(_event(tmp_path, raw) | {"session_id": "other"}) == (0, None)


def test_same_stdout_cannot_suppress_failure_or_changed_stderr(tmp_path):
    """A previous success does not prove that a new failed command was unchanged."""
    text = "important stdout " * 120
    assert run_post(_event(tmp_path, text)) == (0, None)
    for extra in ({"exit_code": 1}, {"stderr": "new diagnostic"}):
        _, response = run_post(_event(tmp_path, text, **extra))
        assert not response or "updatedToolOutput" not in response["hookSpecificOutput"]


def test_recovery_commands_and_previously_filtered_views_are_never_filtered_again(tmp_path):
    """Both advertised recovery routes must expose even large responses intact."""
    event = _event(tmp_path, "\n".join(f"evidence {i}" for i in range(500)))
    _, response = run_post(event)
    view = response["hookSpecificOutput"]["updatedToolOutput"]["stdout"]
    handle = re.search(r"tsr_[a-f0-9]{32}", view)[0]
    output_id = re.search(r"acco output ([a-f0-9]{32})", view)[1]
    assert run_post(_event(tmp_path, view)) == (0, None)
    for command in [f"acco output {output_id}", f"acco recover {handle}", f"uvx acco recover {handle}"]:
        payload = event | {"tool_input": {"command": command}}
        assert run_post(payload) == (0, None)
        assert run_post(payload) == (0, None)
