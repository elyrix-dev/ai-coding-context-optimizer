"""Tests for free/local-model guided Read result proxying."""

from __future__ import annotations

import json
from pathlib import Path

from acco.guard import decide_read
from acco.runtime_config import settings_for
from acco.tool_proxy import latest_user_task, proxy_read


def _large_source(path: Path, *, lines: int = 260) -> str:
    """Write a large source fixture with one task-relevant implementation."""
    body = [f"value_{index} = {index}" for index in range(lines)]
    body[140:145] = [
        "def refresh_session(token):",
        "    if token.expired:",
        "        raise ValueError('expired')",
        "    return rotate_token(token)",
        "",
    ]
    text = "\n".join(body) + "\n"
    path.write_text(text, encoding="utf-8")
    return text


def test_latest_user_task_reads_only_latest_user_message(tmp_path):
    """Transcript context should orient selection without persisting conversation text."""
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "message": {
                            "content": [{"type": "text", "text": "old task"}]
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "content": [{"type": "text", "text": "assistant text"}]
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "message": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": "fix refresh_session token expiry",
                                }
                            ]
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert latest_user_task(transcript) == "fix refresh_session token expiry"


def test_proxy_is_opt_in(tmp_path):
    """Disabled proxying must preserve the historical hook behavior."""
    source = tmp_path / "service.py"
    content = _large_source(source)

    assert proxy_read(tmp_path, source, content, enabled=False, min_tokens=1) is None


def test_deterministic_fallback_returns_exact_task_relevant_source(tmp_path):
    """A missing free model should still return bounded exact source evidence."""
    source = tmp_path / "service.py"
    content = _large_source(source)
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "text",
                            "text": "fix refresh_session token expiry",
                        }
                    ]
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    result = proxy_read(
        tmp_path,
        source,
        content,
        transcript_path=transcript,
        enabled=True,
        provider="deterministic",
        min_tokens=1,
        target_tokens=700,
        model_input_tokens=1200,
        max_ranges=2,
        max_range_lines=40,
    )

    assert result is not None
    assert "ACCO SMART READ" in result
    assert "selector: deterministic-fallback" in result
    assert "def refresh_session(token):" in result
    assert "raise ValueError('expired')" in result
    assert "RECOVERY:" in result
    assert len(result) < len(content)


def test_ollama_range_selection_is_rehydrated_from_exact_source(tmp_path, monkeypatch):
    """Model-provided ranges may select evidence but cannot invent delivered code."""
    source = tmp_path / "service.py"
    content = _large_source(source)

    class _Response:
        """Minimal context-manager response used to fake Ollama."""

        def __enter__(self):
            """Return this fake response."""
            return self

        def __exit__(self, exc_type, exc, tb):
            """Close the fake response without suppressing exceptions."""
            return False

        def read(self):
            """Return one valid Ollama response envelope."""
            selected = {
                "ranges": [{"start": 141, "end": 144}],
            }
            return json.dumps({"response": json.dumps(selected)}).encode()

    monkeypatch.setattr(
        "acco.tool_proxy.request.urlopen",
        lambda *args, **kwargs: _Response(),
    )

    result = proxy_read(
        tmp_path,
        source,
        content,
        enabled=True,
        provider="ollama",
        model="free-coder",
        min_tokens=1,
        target_tokens=800,
        max_ranges=2,
        max_range_lines=20,
    )

    assert result is not None
    assert "selector: ollama:free-coder" in result
    assert "No selector-generated prose is forwarded" in result
    assert "def refresh_session(token):" in result
    assert "return rotate_token(token)" in result


def test_guard_delegates_eligible_large_read_to_posttool_proxy(tmp_path, monkeypatch):
    """Enabled proxying should let eligible full Reads reach PostToolUse."""
    source = tmp_path / "service.py"
    _large_source(source)
    monkeypatch.setenv("ACCO_TOOL_PROXY", "1")
    monkeypatch.setenv("ACCO_TOOL_PROXY_MIN_TOKENS", "1")

    assert decide_read({"file_path": str(source)}, cwd=tmp_path) is None


def test_tool_proxy_config_resolves_toml_and_environment(tmp_path, monkeypatch):
    """Project policy should be explicit and environment overrides should win."""
    (tmp_path / ".acco.toml").write_text(
        """[tool_proxy]
enabled = true
provider = "deterministic"
model = "tiny-coder"
endpoint = "http://127.0.0.1:9999"
min_tokens = 3000
target_tokens = 1200
model_input_tokens = 9000
timeout_seconds = 4.5
max_ranges = 3
max_range_lines = 60
""",
        encoding="utf-8",
    )

    configured = settings_for(tmp_path)
    assert configured.tool_proxy_enabled is True
    assert configured.tool_proxy_provider == "deterministic"
    assert configured.tool_proxy_model == "tiny-coder"
    assert configured.tool_proxy_min_tokens == 3000
    assert configured.tool_proxy_timeout_seconds == 4.5

    monkeypatch.setenv("ACCO_TOOL_PROXY", "0")
    monkeypatch.setenv("ACCO_TOOL_PROXY_PROVIDER", "ollama")
    monkeypatch.setenv("ACCO_TOOL_PROXY_MODEL", "local-model")
    monkeypatch.setenv("ACCO_TOOL_PROXY_MIN_TOKENS", "4200")
    monkeypatch.setenv("ACCO_TOOL_PROXY_MAX_RANGE_LINES", "44")
    overridden = settings_for(tmp_path)

    assert overridden.tool_proxy_enabled is False
    assert overridden.tool_proxy_provider == "ollama"
    assert overridden.tool_proxy_model == "local-model"
    assert overridden.tool_proxy_min_tokens == 4200
    assert overridden.tool_proxy_max_range_lines == 44


def _read_task(tmp_path, task, *, content=None, **options):
    source = tmp_path / "source.py"
    if content is None:
        content = _large_source(source)
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(json.dumps({"type": "user", "prompt": task}))
    return proxy_read(
        tmp_path, source, content, transcript_path=transcript, enabled=True,
        min_tokens=1, **{"target_tokens": 550, **options},
    )


def test_unique_parser_span_and_already_small_read_never_build_prompts(tmp_path, monkeypatch):
    from acco.estimate import estimate_tokens

    def unexpected(*args, **kwargs):
        raise AssertionError("unnecessary model work")

    monkeypatch.setattr("acco.tool_proxy._candidate_evidence", unexpected)
    monkeypatch.setattr("acco.tool_proxy.request.urlopen", unexpected)
    text = _large_source(tmp_path / "source.py").replace("def refresh_session", "@audit\ndef refresh_session")
    result = _read_task(tmp_path, "Fix refresh_session token expiry", content=text)
    assert "selector: exact-symbol" in result
    assert "EXACT SOURCE LINES 141-145\n@audit\ndef refresh_session" in result
    assert "return rotate_token(token)" in result
    assert estimate_tokens(result, ".py") <= 550
    assert _read_task(tmp_path, "inspect logic", content="x = 0\n" * 50) is None
    assert _read_task(tmp_path, "inspect logic", provider="deterministic")


def test_smart_read_leaves_ambiguous_or_incomplete_tasks_to_selector(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr("acco.tool_proxy._ollama_select", lambda **kw: calls.append(kw["task"]))
    source = _large_source(tmp_path / "source.py")
    task = "fix refresh_session"
    _read_task(tmp_path, task, max_range_lines=2)
    _read_task(tmp_path, task, content=source + "\ndef refresh_session(): pass\n")
    _read_task(tmp_path, task, content=source.replace("rotate_token(token)", repr("a" * 2400)))
    _read_task(tmp_path, "find callers of refresh_session")
    _read_task(tmp_path, "compare refresh_session and verify_session")
    _read_task(tmp_path, "fix refresh_session " + "x" * 4000)
    assert len(calls) == 6


def test_smart_read_cache_reuses_coordinates_and_invalidates_inputs(tmp_path, monkeypatch):
    from acco.tool_proxy import SelectedRange, SelectorResult

    calls = []

    def selector(**kwargs):
        calls.append(kwargs["task"])
        return SelectorResult((SelectedRange(141, 144),), "ollama:" + kwargs["model"])

    monkeypatch.setattr("acco.tool_proxy._ollama_select", selector)
    task = "locate sensitive renewal logic"
    result = _read_task(tmp_path, task)
    with monkeypatch.context() as patch:
        patch.setattr("acco.tool_proxy._candidate_evidence", lambda *a, **kw: 1 / 0)
        assert _read_task(tmp_path, task) == result
    assert calls == [task]
    cache = tmp_path / ".ts-state" / "read-selections"
    entry, = cache.rglob("*.json")
    payload = json.loads(entry.read_text())
    assert set(payload) == {"key", "time", "ranges"}
    assert payload["ranges"] == [{"start": 141, "end": 144}]
    assert task not in entry.read_text() and "rotate_token" not in entry.read_text()

    payload["ranges"] = [{"start": False, "end": 9999}]
    entry.write_text(json.dumps(payload))
    assert _read_task(tmp_path, task) == result
    entry.write_text(json.dumps(dict(json.loads(entry.read_text()), time=1)))
    assert _read_task(tmp_path, task) == result
    assert len(calls) == 3
    _read_task(tmp_path, task, model="other")
    _read_task(tmp_path, task, endpoint="http://localhost:11399")
    _read_task(tmp_path, task, max_ranges=1)
    _read_task(tmp_path, "different task")
    source = _large_source(tmp_path / "source.py")
    changed = source.replace("rotate_token", "verify_token")
    assert "return verify_token(token)" in _read_task(tmp_path, task, content=changed)
    assert len(calls) == 8
    monkeypatch.setenv("ACCO_RETRIEVAL_CACHE", "0")
    _read_task(tmp_path, task, content=changed)
    _read_task(tmp_path, task, content=changed)
    assert len(calls) == 10


def test_smart_read_retries_failed_selection_and_ignores_cache_write_errors(tmp_path, monkeypatch):
    from acco.tool_proxy import SelectedRange, SelectorResult

    calls = []

    def selector(**kwargs):
        calls.append(1)
        if len(calls) > 1:
            return SelectorResult((SelectedRange(141, 144),), "ollama:free")

    def fail_write(*args):
        raise OSError("read-only state")

    monkeypatch.setattr("acco.tool_proxy._ollama_select", selector)
    monkeypatch.setattr("acco.tool_proxy._atomic_write", fail_write)
    assert "deterministic-fallback" in _read_task(tmp_path, "inspect logic")
    assert "selector: ollama:free" in _read_task(tmp_path, "inspect logic")
    assert len(calls) == 2


def test_smart_read_never_mislabels_a_partial_line(tmp_path, monkeypatch):
    source = "x = " + repr("x" * 9000) + "\n"
    monkeypatch.setattr("acco.tool_proxy._ollama_select", lambda **kw: 1 / 0)
    assert _read_task(tmp_path, "inspect logic", content=source) is None


def test_smart_read_concurrent_identical_misses_select_once(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from acco.efficiency.store import events_path
    from acco.tool_proxy import SelectedRange, SelectorResult

    source = tmp_path / "source.py"
    content = _large_source(source)
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(json.dumps({"type": "user", "prompt": "locate renewal logic"}))
    calls = []

    def selector(**kwargs):
        calls.append(kwargs["task"])
        return SelectorResult((SelectedRange(141, 144),), "ollama:" + kwargs["model"])

    def read(_):
        return proxy_read(tmp_path, source, content, transcript_path=transcript,
                          enabled=True, min_tokens=1, target_tokens=550)

    monkeypatch.setattr("acco.tool_proxy._ollama_select", selector)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(read, range(4)))
    assert calls == ["locate renewal logic"]
    assert len(set(results)) == 1
    assert "return rotate_token(token)" in results[0]
    events = [json.loads(line) for line in events_path(tmp_path).read_text().splitlines()]
    assert sum(row["selector_cache_hit"] for row in events) == 3
    assert sum(row["selector_attempted"] for row in events) == 1
