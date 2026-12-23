"""Share one in-flight text generation only with exact, explicitly keyed retries."""

from __future__ import annotations

from concurrent.futures import Future
from contextlib import contextmanager
import hashlib
import json
from threading import Lock
from urllib.parse import urlsplit
from urllib.request import Request

_MAX_ACTIVE = 32
_MAX_RESPONSE = 1024 * 1024
_PATHS = {"/v1/messages", "/v1/chat/completions", "/v1/responses"}


def retry_identity(request: Request, raw: bytes) -> bytes | None:
    """Fingerprint a stateless generation, including all forwarded credentials."""
    if request.get_method() != "POST" or not request.data:
        return None
    headers = {k.lower(): v for k, v in request.header_items()}
    if not headers.get("idempotency-key", "").strip():
        return None
    if not (headers.get("authorization") or headers.get("x-api-key")):
        return None
    if "cookie" in headers or "content-encoding" in headers:
        return None
    path = urlsplit(request.full_url).path
    if path not in _PATHS or "application/json" not in headers.get("content-type", "").lower():
        return None
    try:
        body = json.loads(request.data)
    except (ValueError, RecursionError):
        return None
    if not isinstance(body, dict) or body.get("stream", False) is not False:
        return None
    if any(field in body for field in (
        "tools", "tool_choice", "functions", "function_call", "previous_response_id",
        "conversation", "background", "mcp_servers", "container", "web_search_options",
    )):
        return None
    if body.get("store", path == "/v1/responses") is not False:
        return None
    if path == "/v1/responses":
        if not isinstance(body.get("input"), str):
            return None
    else:
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            return None
        if any(
            not isinstance(m, dict) or m.get("role") not in ("system", "developer", "user", "assistant")
            or not isinstance(m.get("content"), str) or set(m) - {"role", "content", "name"}
            for m in messages
        ):
            return None
    # Match both sides of any request transformation. Only opaque fingerprints
    # enter the registry, which is local to one running proxy.
    identity = [request.full_url, sorted(headers.items()),
                hashlib.sha256(raw).hexdigest(), hashlib.sha256(request.data).hexdigest()]
    return hashlib.sha256(json.dumps(identity).encode()).digest()


def shareable_size(response) -> int:
    """Limit capture to small, fixed-length JSON successes with no session state."""
    headers = response.headers
    if response.status != 200 or any(
        name in headers for name in ("Set-Cookie", "Transfer-Encoding", "Content-Encoding")
    ):
        return 0
    if headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
        return 0
    try:
        size = int(headers.get("Content-Length", "0"))
    except ValueError:
        return 0
    return size if 0 < size <= _MAX_RESPONSE else 0


def successful_json(data: bytes) -> bool:
    """Reject malformed or failed results even when their HTTP status was 200."""
    try:
        body = json.loads(data)
    except (ValueError, RecursionError):
        return False
    return (
        isinstance(body, dict) and not body.get("error")
        and body.get("status", "completed") == "completed"
        and any(isinstance(body.get(field), list) and body[field]
                for field in ("choices", "content", "output"))
    )


class PendingRetries:
    """Keep waiters only for the lifetime of the upstream request."""

    def __init__(self):
        """Create a bounded registry owned by one proxy listener."""
        self._lock = Lock()
        self._active: dict[bytes, Future] = {}

    @contextmanager
    def claim(self, key: bytes | None):
        """Elect one owner and unblock waiters on every exit, including errors."""
        if key is None:
            yield None, False
            return
        with self._lock:
            pending = self._active.get(key)
            if pending is not None and pending.done():
                # Accounting can outlive the final byte. A completed result is
                # never eligible for a new request.
                pending = None
                owner = False
            else:
                owner = pending is None and len(self._active) < _MAX_ACTIVE
            if owner:
                pending = self._active[key] = Future()
        try:
            yield pending, owner
        finally:
            if owner:
                with self._lock:
                    self._active.pop(key, None)
                if not pending.done():
                    pending.set_result(None)
