"""Universal recoverable context routing for large tool and provider payloads."""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from io import StringIO
import json
import re
from typing import Any

from .browser_context import compress_browser_payload, detect_browser_payload_kind, looks_like_browser_json
from .estimate import estimate_tokens
from .output.json_records import diagnostic_field, has_diagnostic, parse_tool_json
from .output.pipeline import process_output
from .recovery import RecoveryCapacityError, RecoveryStore, object_recovery_handle, recovery_handle
from .tool_field_learning import important_field_names, observe_tool_json

_WORD = re.compile(r"[A-Za-z0-9_./:@-]{2,}")
_LOG_HINT = re.compile(
    r"(?im)(?:^|\s)(?:DEBUG|INFO|WARN|WARNING|ERROR|FATAL|TRACE)[:\s]|"
    r"Traceback \(most recent call last\)|\bat \S+[:(]\d+"
)
_HTML_HINT = re.compile(r"<(?:html|body|div|table|form|button|a|input)\b", re.I)
_SEARCH_HINT = re.compile(r"(?m)^(?:[^\n:]+:\d+(?::\d+)?:|https?://\S+)")
_CRITICAL = re.compile(r"(?i)(error|exception|fail|fatal|panic|traceback|assert|caused by|\b(?:critical|warn(?:ing)?)\b)")


@dataclass(frozen=True)
class ContextRouteResult:
    """Describe one universal context transformation."""

    text: str
    kind: str
    changed: bool
    original_tokens: int
    output_tokens: int
    recovery_handle: str | None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe routing result."""
        return {
            "text": self.text,
            "kind": self.kind,
            "changed": self.changed,
            "original_tokens": self.original_tokens,
            "output_tokens": self.output_tokens,
            "recovery_handle": self.recovery_handle,
            "metadata": self.metadata,
        }


def _terms(value: str) -> set[str]:
    """Return bounded lowercase focus terms."""
    return {match.group(0).lower() for match in _WORD.finditer(value)}


def detect_context_kind(text: str) -> str:
    """Classify a payload using deterministic syntax/content signals."""
    stripped = text.lstrip()
    if not stripped:
        return "plain"
    if stripped.startswith(("[", "{")):
        try:
            value = json.loads(stripped)
        except RecursionError:
            # Keep parser overflows on the JSON path, which passes them through.
            return "json"
        except ValueError:
            pass
        else:
            return "browser-json" if looks_like_browser_json(value) else "json"
    # A diff containing HTML tags or log statements is still a patch.
    if re.search(r"(?m)^diff --(?:git|cc|combined) ", text):
        return "plain"
    browser_kind = detect_browser_payload_kind(text)
    if browser_kind == "html":
        return "html"
    if browser_kind == "ax":
        return "browser-ax"
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) >= 4:
        first = lines[0]
        for delimiter in (",", "\t", "|"):
            if delimiter in first:
                widths = [len(line.split(delimiter)) for line in lines[:8]]
                if min(widths, default=0) >= 2 and max(widths) == min(widths):
                    return "table"
    if _LOG_HINT.search(text):
        return "log"
    if len(lines) >= 4 and sum(bool(_SEARCH_HINT.search(line)) for line in lines[:30]) >= 3:
        return "search-results"
    return "plain"


def _contains_terms(value: Any, query_terms: set[str]) -> bool:
    """Return whether serialized value contains at least one focus term."""
    if not query_terms:
        return False
    rendered = json.dumps(value, ensure_ascii=False).lower()
    return any(term in rendered for term in query_terms)


def _compact_json_value(
    value: Any,
    query_terms: set[str],
    depth: int = 0,
    important_fields: set[str] | None = None,
) -> Any:
    """Compact large JSON containers while retaining schema and focused samples."""
    important = important_fields or set()
    if isinstance(value, dict) and any(diagnostic_field(str(k), v) for k, v in value.items()):
        return value
    if depth >= 4:
        if has_diagnostic(value):
            return value
        if isinstance(value, dict):
            learned = {
                str(key): item
                for key, item in value.items()
                if str(key) in important
            }
            if learned:
                return {
                    "_acco": {
                        "type": "dict",
                        "items": len(value),
                        "learned_fields": len(learned),
                    },
                    **learned,
                }
            return {"_acco": {"type": "dict", "items": len(value)}}
        if isinstance(value, list):
            return {"_acco": {"type": "list", "items": len(value)}}
        return value
    if isinstance(value, dict):
        items = list(value.items())
        selected = items
        omitted = 0
        if len(items) > 16:
            selected_keys: list[str] = []
            for key, item in items:
                key_text = str(key)
                if key_text in important or (
                    query_terms
                    and (
                        any(term in key_text.lower() for term in query_terms)
                        or _contains_terms(item, query_terms)
                    )
                ):
                    selected_keys.append(key_text)
            for key, _item in items[:8]:
                key_text = str(key)
                if key_text not in selected_keys:
                    selected_keys.append(key_text)
            selected_key_set = set(selected_keys[:16])
            selected = [
                (key, item)
                for key, item in items
                if str(key) in selected_key_set or has_diagnostic(item)
            ]
            omitted = len(items) - len(selected)
        compacted = {
            str(key): _compact_json_value(
                item,
                query_terms,
                depth + 1,
                important,
            )
            for key, item in selected
        }
        if omitted:
            compacted["_acco_omitted_fields"] = omitted
        return compacted
    if isinstance(value, list):
        if len(value) <= 10:
            return [
                _compact_json_value(item, query_terms, depth + 1, important)
                for item in value
            ]
        # Select positions rather than comparing rows. Equal records may
        # describe different failures. Mandatory evidence never competes
        # with optional samples, tool hints or common query terms.
        critical: set[int] = set()
        learned: list[int] = []
        focused: list[int] = []
        for index, item in enumerate(value):
            if has_diagnostic(item):
                critical.add(index)
            elif important and len(learned) < 4 and isinstance(item, dict) and any(
                str(key) in important and field not in (None, "", False, [], {})
                for key, field in item.items()
            ):
                learned.append(index)
            if len(focused) < 6 and _contains_terms(item, query_terms):
                focused.append(index)
        optional = list(dict.fromkeys([*learned, *focused, 0, 1, 2]))[:6]
        if not learned and not focused:
            optional.append(len(value) - 1)
        indices = sorted(critical.union(optional))
        if len(indices) == len(value):
            return value
        return {
            "_acco": {
                "type": "list",
                "items": len(value),
                "shown": len(indices),
                "focused": bool(focused),
            },
            "items": [
                value[i] if i in critical else _compact_json_value(
                    value[i], query_terms, depth + 1, important
                )
                for i in indices
            ],
        }
    return value


def compact_json_value(
    value: Any,
    *,
    query: str = "",
    important_fields: set[str] | None = None,
) -> Any:
    """Return ACCO's deterministic structural JSON compaction for SDK middleware.

    The returned value is JSON-compatible when the input is JSON-compatible.
    This helper performs no persistence by itself; callers that accept a lossy
    result must apply ACCO's normal exact-recovery gate.
    """
    return _compact_json_value(value, _terms(query), important_fields=important_fields)


def _compress_log(text: str, query: str, max_lines: int) -> tuple[str, dict[str, Any]]:
    """Retain log diagnostics, query matches, and bounded head/tail context."""
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text, {}
    query_terms = _terms(query)
    selected = {i for i, line in enumerate(lines) if _CRITICAL.search(line)}
    critical = len(selected)
    if critical > max_lines:
        return text, {"critical_lines": critical, "focused_lines": 0}
    edge = min(12, (max_lines - critical) // 2)
    selected.update(range(edge))
    selected.update(range(len(lines) - edge, len(lines)))
    focused = 0
    for index, line in enumerate(lines):
        if len(selected) >= max_lines:
            break
        if index not in selected and query_terms:
            lowered = line.lower()
            if any(term in lowered for term in query_terms):
                selected.add(index)
                focused += 1
    ordered = sorted(selected) or [len(lines) - 1]
    body = [
        f"[acco log: {len(lines)} lines -> {len(ordered)} retained]",
        *(lines[index] for index in ordered),
    ]
    return "\n".join(body) + "\n", {
        "critical_lines": critical,
        "focused_lines": focused,
    }


def _table_delimiter(text: str) -> str | None:
    """Return a stable delimiter for a simple rectangular text table."""
    first = next((line for line in text.splitlines() if line.strip()), "")
    for delimiter in ("\t", ",", "|"):
        if delimiter in first:
            return delimiter
    return None


def _compress_table(text: str, query: str, max_lines: int) -> tuple[str, dict[str, Any]]:
    """Keep a table header plus focused/sample rows using the original delimiter."""
    delimiter = _table_delimiter(text)
    if delimiter is None:
        return text, {}
    try:
        rows = list(csv.reader(StringIO(text), delimiter=delimiter))
    except csv.Error:
        return text, {}
    if len(rows) <= max_lines or not rows or max_lines < 2:
        return text, {}
    query_terms = _terms(query)
    header = rows[0]
    selected = {0}
    focused = []
    for index, row in enumerate(rows[1:], 1):
        content = " ".join(row)
        if _CRITICAL.search(content):
            selected.add(index)
        elif query_terms and len(focused) < max_lines:
            lowered = content.lower()
            if any(term in lowered for term in query_terms):
                focused.append(index)
    if len(selected) > max_lines:
        return text, {"rows": len(rows) - 1, "shown": len(rows) - 1}
    for index in [*focused, len(rows) - 1, *range(1, max_lines)]:
        if len(selected) >= max_lines:
            break
        selected.add(index)
    shown = [rows[index] for index in sorted(selected) if index]
    output = StringIO()
    writer = csv.writer(output, delimiter=delimiter, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(shown)
    output.write(f"[acco table: {len(rows) - 1} rows -> {len(shown)} shown]\n")
    return output.getvalue(), {"rows": len(rows) - 1, "shown": len(shown)}


def _compress_search_results(text: str, query: str, max_lines: int) -> tuple[str, dict[str, Any]]:
    """Deduplicate search-result lines and prioritize exact query matches."""
    lines = [line for line in text.splitlines() if line.strip()]
    query_terms = _terms(query)
    unique = list(dict.fromkeys(lines))
    focused = [
        line for line in unique
        if query_terms and any(term in line.lower() for term in query_terms)
    ]
    focused_lines = set(focused)
    remainder = [line for line in unique if line not in focused_lines]
    kept = (focused + remainder)[:max_lines]
    if len(kept) >= len(lines):
        return text, {}
    body = [
        f"[acco search results: {len(lines)} lines -> {len(kept)} retained]",
        *kept,
    ]
    return "\n".join(body) + "\n", {
        "results": len(lines),
        "unique": len(unique),
        "shown": len(kept),
    }


def _compress_plain(text: str, command: str, max_lines: int) -> tuple[str, dict[str, Any]]:
    """Use the existing failure-aware output pipeline for arbitrary text."""
    result = process_output(
        text,
        command or "context-router",
        max_lines=max_lines,
        keep_tail=min(24, max(0, max_lines // 4)),
        min_reduction=0.02,
    )
    return result.text, {
        "processor": result.processor,
        "failed": result.failed,
    }


def route_context(
    text: str,
    *,
    query: str = "",
    recovery: RecoveryStore,
    command: str = "",
    max_lines: int = 120,
    min_reduction: float = 0.08,
    tool_key: str = "generic-json",
) -> ContextRouteResult:
    """Route a payload through its safest compact representation.

    Every lossy transform is accepted only after exact bytes are durably stored.
    If recovery capacity is unavailable or the replacement is not materially
    smaller, the original payload is returned unchanged.
    """
    if max_lines <= 0:
        raise ValueError("context router max_lines must be positive")
    if not 0 <= min_reduction < 1:
        raise ValueError("context router min_reduction must be in [0, 1)")
    original_tokens = estimate_tokens(text)
    kind = detect_context_kind(text)
    if not text:
        return ContextRouteResult(text, kind, False, 0, 0, None, {})

    if kind in {"html", "browser-ax", "browser-json"}:
        format_hint = {
            "html": "html",
            "browser-ax": "ax",
            "browser-json": "json",
        }[kind]
        browser = compress_browser_payload(
            text,
            query=query,
            max_lines=max_lines,
            recovery=recovery,
            format_hint=format_hint,
            min_reduction=min_reduction,
        )
        return ContextRouteResult(
            browser.text,
            kind,
            browser.changed,
            browser.original_tokens,
            browser.output_tokens,
            browser.recovery_handle,
            {
                "matched_terms": list(browser.matched_terms),
                "browser_kind": browser.kind,
                "source_items": browser.source_items,
                "shown_items": browser.shown_items,
                "interactive_items": browser.interactive_items,
            },
        )
    parsed_json = None
    learned_fields: set[str] = set()
    if kind == "json":
        try:
            parsed_json = parse_tool_json(text)
        except (ValueError, RecursionError):
            return ContextRouteResult(text, kind, False, original_tokens, original_tokens, None, {})
        try:
            observe_tool_json(recovery.root, tool_key, parsed_json)
            learned_fields = important_field_names(recovery.root, tool_key)
        except (ValueError, TypeError, OSError):
            learned_fields = set()
        try:
            compact = compact_json_value(parsed_json, query=query, important_fields=learned_fields)
            candidate = json.dumps(compact, ensure_ascii=False, separators=(",", ":")) + "\n"
            candidate.encode()
        except (ValueError, RecursionError):
            return ContextRouteResult(text, kind, False, original_tokens, original_tokens, None, {})
        metadata = {
            "json_root": type(parsed_json).__name__,
            "tool_key": tool_key,
            "learned_field_hints": len(learned_fields),
        }
    elif kind == "table":
        candidate, metadata = _compress_table(text, query, max_lines)
    elif kind == "log":
        candidate, metadata = _compress_log(text, query, max_lines)
    elif kind == "search-results":
        candidate, metadata = _compress_search_results(text, query, max_lines)
    else:
        candidate, metadata = _compress_plain(text, command, max_lines)

    def render(handle: str, typed: str | None = None) -> str:
        """Count the same recovery instructions the model will actually see."""
        suffix = f"; selective: {typed}" if typed else ""
        return candidate.rstrip("\n") + f"\n[acco recovery: {handle}{suffix}]\n"

    def fits(view: str) -> bool:
        """Require a material net token reduction and no byte expansion."""
        tokens = estimate_tokens(view)
        return (
            tokens < original_tokens
            and 1 - tokens / original_tokens >= min_reduction
            and len(view.encode()) < len(text.encode())
        )

    # Both handle formats are fixed width. Do not use any of the no-eviction
    # recovery store for a view that would fail after instructions are added.
    if candidate == text or not fits(render(recovery_handle(b""))):
        return ContextRouteResult(
            text, kind, False, original_tokens, original_tokens, None, metadata
        )

    try:
        handle = recovery.put(
            text,
            content_type="application/json" if kind == "json" else "text/plain",
            metadata={"transform": "context-router", "kind": kind, **metadata},
        )
    except RecoveryCapacityError:
        return ContextRouteResult(
            text, kind, False, original_tokens, original_tokens, None, metadata
        )
    typed_handle = None
    if kind == "json" and parsed_json is not None and fits(render(handle, object_recovery_handle({}))):
        try:
            typed_handle = recovery.put_object(
                parsed_json,
                object_type="tool-json",
                metadata={
                    "transform": "context-router",
                    "kind": kind,
                    "tool_key": tool_key,
                },
                dependencies=[handle],
            )
        except (RecoveryCapacityError, ValueError):
            typed_handle = None
    rendered = render(handle, typed_handle)
    if not fits(rendered):
        return ContextRouteResult(
            text, kind, False, original_tokens, original_tokens, None, metadata
        )
    if typed_handle:
        metadata["typed_recovery_handle"] = typed_handle
    return ContextRouteResult(
        rendered, kind, True, original_tokens, estimate_tokens(rendered), handle, metadata
    )
