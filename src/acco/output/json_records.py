"""Conservative JSON parsing, diagnostic detection and complete record packing."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
import math
from typing import Any

_RESERVED = {"_acco", "_acco_omitted_fields", "_acco_omitted_items", "_acco_columns", "_acco_rows"}
_FAILURES = {"error", "failed", "failure", "fatal", "critical", "warning", "warn", "panic"}


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Decline ambiguous objects and keys that could be mistaken for ACCO metadata."""
    obj = dict(pairs)
    if len(obj) != len(pairs) or _RESERVED.intersection(obj):
        raise ValueError("ambiguous JSON fields")
    return obj


def _integer(token: str) -> int:
    """Preserve signed zero by declining a rewrite that would erase its sign."""
    if token == "-0":
        raise ValueError("signed JSON zero")
    return int(token)


def _number(token: str) -> float:
    """Reject non-finite numbers and decimals that would round on re-encoding."""
    value = float(token)
    try:
        exact = math.isfinite(value) and Decimal(str(value)) == Decimal(token)
    except InvalidOperation:
        exact = False
    if not exact:
        raise ValueError("inexact JSON number")
    return value


def parse_tool_json(text: str) -> Any:
    """Read tool JSON only when its values are safe to serialize again."""
    return json.loads(
        text, object_pairs_hook=_unique_fields, parse_int=_integer, parse_float=_number, parse_constant=_number
    )


def diagnostic_field(key: str, item: Any) -> bool:
    """Identify explicit errors, negative outcomes and HTTP failures."""
    name = key.lower().replace("_", "").replace("-", "")
    if name in {"ok", "success", "passed"} and item is False:
        return True
    if name in {"status", "statuscode", "httpstatus", "httpstatuscode", "state", "level", "severity"}:
        if isinstance(item, str) and item.lower() in _FAILURES:
            return True
        if name.startswith(("status", "http")) and isinstance(item, (int, str)):
            code = str(item)
            return len(code) == 3 and code.isascii() and code.isdigit() and 400 <= int(code) <= 599
    if any(token in name for token in ("error", "exception", "warning", "failure", "failed", "traceback")):
        return bool(item)
    return False


def has_diagnostic(value: Any) -> bool:
    """Look through nested records, including lists of validation results."""
    if isinstance(value, dict):
        return any(
            diagnostic_field(str(key), item) or has_diagnostic(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(has_diagnostic(item) for item in value)
    return False


def _pack_rows(value: Any) -> Any:
    """Factor repeated field names only for arrays with identical ordered keys."""
    if not isinstance(value, list) or len(value) < 4 or not isinstance(value[0], dict):
        return value
    columns = list(value[0])
    if not columns or any(not isinstance(row, dict) or list(row) != columns for row in value):
        return value
    return {"_acco_columns": columns, "_acco_rows": [list(row.values()) for row in value]}


def pack_dense_json(text: str) -> str:
    """Keep every record and value in a dense top-level or enveloped JSON array."""
    if not text.lstrip().startswith(("[", "{")):
        return text
    try:
        value = parse_tool_json(text)
        if isinstance(value, dict):
            packed = {key: _pack_rows(item) for key, item in value.items()}
            if all(packed[key] is item for key, item in value.items()):
                return text
        else:
            packed = _pack_rows(value)
            if packed is value:
                return text
        result = json.dumps(packed, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        return result if len(result.encode()) < len(text.encode()) else text
    except (ValueError, RecursionError):
        return text
