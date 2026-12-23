"""Content-type-aware fallback processors for unknown command output."""

from __future__ import annotations

import csv
import io
import json
import re

from ..browser_context import compress_browser_payload, detect_browser_payload_kind
from .json_records import has_diagnostic, parse_tool_json
from .text import ensure_newline

_LOG_LINE = re.compile(
    r"(?i)^(?:\[?\d{4}-\d{2}-\d{2}[T ][^\]]*\]?\s*)?"
    r"(?:TRACE|DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL|CRITICAL)\b"
)
_IMPORTANT_LOG = re.compile(
    r"(?i)\b(ERROR|FATAL|CRITICAL|WARN(?:ING)?|exception|traceback|panic|fail(?:ed|ure)?|AssertionError)\b"
)


class _PayloadOnly:
    """Base class for processors selected by payload shape rather than command."""

    priority = 800
    handles_failure = False

    def matches(self, command: str) -> bool:
        """Decline command-name matching so payload routing can decide."""
        del command
        return False


class BrowserPagePayloadProcessor(_PayloadOnly):
    """Focus HTML/AX page dumps even when the producing command is unknown."""

    name = "payload-page"
    priority = 805
    handles_failure = True

    def matches_payload(self, text: str) -> bool:
        """Return whether text looks like a substantial HTML or AX page dump."""
        if len(text) < 2000:
            return False
        return detect_browser_payload_kind(text) in {"html", "ax"}

    def compress(
        self,
        command: str,
        text: str,
        *,
        failed: bool,
        max_lines: int,
        keep_tail: int,
    ) -> str:
        """Focus structural/actionable page evidence under the line budget."""
        del command, failed, keep_tail
        result = compress_browser_payload(
            text,
            max_lines=max(20, max_lines),
            recovery=None,
            format_hint="auto",
        )
        return result.text if result.changed else text


class JsonPayloadProcessor(_PayloadOnly):
    """Compact very large JSON arrays while preserving object/scalar fields."""

    name = "payload-json"
    priority = 810

    def matches_payload(self, text: str) -> bool:
        """Return whether text is a large valid JSON payload."""
        stripped = text.lstrip()
        if not stripped.startswith(("{", "[")):
            return False
        try:
            json.loads(text)
        except (ValueError, TypeError, RecursionError):
            return False
        return len(text.splitlines()) > 20 or len(text) > 5000

    def _compact(self, value, depth: int = 0):
        """Recursively bound large arrays while preserving JSON structure."""
        if depth >= 5:
            return value
        if isinstance(value, list):
            if len(value) <= 12:
                return [self._compact(item, depth + 1) for item in value]
            edge_indexes = set(range(min(5, len(value))))
            edge_indexes.update(range(max(0, len(value) - 4), len(value)))
            anomaly_indexes = {
                index for index, item in enumerate(value)
                if has_diagnostic(item)
            }
            keep_indexes = sorted(edge_indexes | anomaly_indexes)
            out = []
            previous = -1
            for index in keep_indexes:
                gap = index - previous - 1
                if gap:
                    out.append({"_acco_omitted_items": gap})
                out.append(self._compact(value[index], depth + 1))
                previous = index
            trailing = len(value) - previous - 1
            if trailing:
                out.append({"_acco_omitted_items": trailing})
            return out
        if isinstance(value, dict):
            return {
                str(key): self._compact(item, depth + 1)
                for key, item in value.items()
            }
        return value

    def compress(
        self,
        command: str,
        text: str,
        *,
        failed: bool,
        max_lines: int,
        keep_tail: int,
    ) -> str:
        """Serialize a bounded structural JSON representation."""
        del command, failed, max_lines, keep_tail
        try:
            value = parse_tool_json(text)
            candidate = json.dumps(
                self._compact(value),
                ensure_ascii=False,
                separators=(",", ":"),
            )
            candidate.encode()
        except (ValueError, RecursionError):
            return text
        return ensure_newline(candidate) if len(candidate) < len(text) else text


class CsvPayloadProcessor(_PayloadOnly):
    """Bound large CSV/TSV payloads while preserving schema, edges, and anomalies."""

    name = "payload-delimited"
    priority = 815

    def _parse(self, text: str):
        """Parse a likely delimited table conservatively."""
        sample = text[:8192]
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",\t;")
            rows = list(csv.reader(io.StringIO(text), dialect))
        except (csv.Error, UnicodeError):
            return None, None
        if len(rows) < 40 or not rows or len(rows[0]) < 2:
            return None, None
        width = len(rows[0])
        if sum(len(row) == width for row in rows[:100]) < min(30, len(rows[:100]) * 0.8):
            return None, None
        return dialect, rows

    def matches_payload(self, text: str) -> bool:
        """Return whether text is a substantial CSV/TSV-style table."""
        dialect, rows = self._parse(text)
        return dialect is not None and rows is not None

    def compress(self, command: str, text: str, *, failed: bool, max_lines: int, keep_tail: int) -> str:
        """Keep header, bounded edges, and rows containing diagnostic terms."""
        del command, failed
        dialect, rows = self._parse(text)
        if dialect is None or rows is None:
            return text
        budget = max(12, min(max_lines, 50))
        header = rows[0]
        body = rows[1:]
        head = max(4, budget // 3)
        tail = max(3, min(keep_tail, budget // 3))
        indexes = set(range(head)) | set(range(len(body) - tail, len(body)))
        indexes.update(i for i, row in enumerate(body) if _IMPORTANT_LOG.search(" ".join(row)))
        if len(indexes) >= len(body) or len(indexes) > budget - 2:
            return text
        out = io.StringIO()
        writer = csv.writer(out, dialect=dialect, lineterminator="\n")
        writer.writerow(header)
        previous = -1
        for index in sorted(indexes):
            gap = index - previous - 1
            if gap:
                writer.writerow([f"... {gap} row(s) omitted ...", *([""] * (len(header) - 1))])
            writer.writerow(body[index])
            previous = index
        candidate = out.getvalue()
        return candidate if len(candidate) < len(text) else text


class DiffPayloadProcessor(_PayloadOnly):
    """Remove unchanged diff context while preserving every changed line."""

    name = "payload-diff"
    priority = 820

    def matches_payload(self, text: str) -> bool:
        """Return whether text is a substantial unified Git diff."""
        lines = text.splitlines()
        return (
            len(lines) > 30
            and any(line.startswith("diff --git ") for line in lines)
            and any(line.startswith("@@ ") for line in lines)
        )

    def compress(
        self,
        command: str,
        text: str,
        *,
        failed: bool,
        max_lines: int,
        keep_tail: int,
    ) -> str:
        """Keep diff structure and every changed line while dropping context."""
        del command, failed, max_lines, keep_tail
        out: list[str] = []
        omitted = 0

        def flush() -> None:
            """Emit one marker for the accumulated unchanged context."""
            nonlocal omitted
            if omitted:
                out.append(f" ... {omitted} unchanged diff context line(s) omitted ...")
                omitted = 0

        for line in text.splitlines():
            # Only space-prefixed context can be omitted from a unified hunk.
            if not line.startswith(" "):
                flush()
                out.append(line)
            else:
                omitted += 1
        flush()
        candidate = "\n".join(out) + "\n"
        return candidate if len(candidate) < len(text) else text


class LogPayloadProcessor(_PayloadOnly):
    """Bound generic timestamped/leveled logs while retaining diagnostics."""

    name = "payload-log"
    priority = 830
    handles_failure = True

    def matches_payload(self, text: str) -> bool:
        """Return whether text resembles a large leveled log stream."""
        lines = text.splitlines()
        if len(lines) < 80:
            return False
        sample = lines[: min(100, len(lines))]
        matches = sum(bool(_LOG_LINE.search(line)) for line in sample)
        return matches >= max(10, len(sample) // 3)

    def compress(
        self,
        command: str,
        text: str,
        *,
        failed: bool,
        max_lines: int,
        keep_tail: int,
    ) -> str:
        """Keep diagnostics plus bounded head and tail log evidence."""
        del command, failed
        lines = text.splitlines()
        indexes = {i for i, line in enumerate(lines) if _IMPORTANT_LOG.search(line)}
        if len(indexes) > max(20, max_lines):
            return text
        indexes.update(range(5))
        indexes.update(range(max(0, len(lines) - max(10, keep_tail)), len(lines)))
        if len(indexes) >= len(lines):
            return text
        merged = [lines[i] for i in sorted(indexes)]
        return (
            f"[filtered generic log: {len(lines)} lines -> {len(merged)} kept]\n"
            + "\n".join(merged)
            + "\n"
        )


class TablePayloadProcessor(_PayloadOnly):
    """Bound large Markdown tables while retaining header and both edges."""

    name = "payload-table"
    priority = 840

    def matches_payload(self, text: str) -> bool:
        """Return whether text is predominantly a large Markdown table."""
        lines = text.splitlines()
        if len(lines) < 40:
            return False
        table_lines = sum(line.count("|") >= 2 for line in lines)
        return table_lines >= len(lines) * 0.8

    def compress(
        self,
        command: str,
        text: str,
        *,
        failed: bool,
        max_lines: int,
        keep_tail: int,
    ) -> str:
        """Keep table headers and bounded leading/trailing rows."""
        del command, failed
        lines = text.splitlines()
        budget = max(12, min(max_lines, 40))
        if len(lines) <= budget:
            return text
        head_count = max(4, budget // 2)
        tail_count = max(3, min(keep_tail, budget - head_count - 1))
        middle = lines[head_count:-tail_count]
        important = [line for line in middle if _IMPORTANT_LOG.search(line)]
        omitted = len(middle) - len(important)
        if not omitted or len(important) > budget:
            return text
        candidate = [
            *lines[:head_count],
            f"| ... {omitted} row(s) omitted across middle ... |",
            *important,
            *lines[-tail_count:],
        ]
        return "\n".join(candidate) + "\n"


def payload_processors() -> list:
    """Return fresh payload-aware processors."""
    return [
        BrowserPagePayloadProcessor(),
        JsonPayloadProcessor(),
        CsvPayloadProcessor(),
        DiffPayloadProcessor(),
        LogPayloadProcessor(),
        TablePayloadProcessor(),
    ]
