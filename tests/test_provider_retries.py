"""Regression tests for duplicate provider requests, with a stub upstream."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from email.message import Message
from http.server import ThreadingHTTPServer
import io
import json
from threading import Event, Thread
from urllib.request import Request, urlopen

import pytest

from acco.provider_proxy import ProviderProxyConfig, _handler_factory
from acco.provider_retries import PendingRetries, retry_identity, shareable_size, successful_json

_BODY = {"model": "demo", "messages": [{"role": "user", "content": "hello"}]}
_HEADERS = {
    "Content-Type": "application/json",
    "Authorization": "Bearer fake-a",
    "Idempotency-Key": "logical-request-01",
}
_PATH = "/v1/chat/completions"
_REPLY = b'{"choices":[{"message":{"content":"result"}}], "usage":{"total_tokens":12}}'


def _key(body=None, headers=None, path=_PATH, raw=None):
    data = json.dumps(_BODY if body is None else body).encode()
    req = Request("https://example.test" + path, data=data,
                  headers=_HEADERS if headers is None else headers)
    return retry_identity(req, data if raw is None else raw)


def test_retry_requires_explicit_same_identity_full_input_and_destination():
    key = _key()
    assert key and key == _key()
    assert key != _key(raw=b"other original bytes")
    assert key != _key(body=dict(_BODY, model="other"))
    assert key != _key(headers=dict(_HEADERS, Authorization="Bearer fake-b"))
    assert key != _key(headers=dict(_HEADERS, **{"Idempotency-Key": "second"}))
    assert key != _key(headers=dict(_HEADERS, **{"OpenAI-Project": "other"}))
    assert key != _key(path=_PATH + "?api-version=2")
    for field in ("Idempotency-Key", "Authorization"):
        assert _key(headers={k: v for k, v in _HEADERS.items() if k != field}) is None
    assert _key(headers=dict(_HEADERS, Cookie="session=b")) is None
    assert _key(path="/v1/files") is None
    assert _key(path="/v1/messages") is not None
    assert _key(path="/v1/responses", body={"input": "hello"}) is None
    assert _key(path="/v1/responses", body={"input": "hello", "store": False}) is not None


@pytest.mark.parametrize("extra", [
    {"stream": True}, {"tools": [{"type": "function"}]}, {"background": True},
    {"previous_response_id": "response"}, {"store": True}, {"conversation": "prior"},
    {"messages": [{"role": "tool", "content": "result"}]},
    {"messages": [{"role": "user", "content": [{"type": "image"}]}]},
])
def test_stateful_tool_stream_and_multimodal_requests_bypass(extra):
    assert _key(body={**_BODY, **extra}) is None


class _Response(io.BytesIO):
    """Fixed-length provider response shaped like the urllib transport."""

    def __init__(self, data=_REPLY):
        super().__init__(data)
        self.status = 200
        self.headers = Message()
        self.headers["content-type"] = "application/json"
        self.headers["content-length"] = str(len(data))


def test_only_small_complete_json_successes_qualify():
    response = _Response()
    assert shareable_size(response) == len(_REPLY)
    response.headers["set-cookie"] = "private"
    assert shareable_size(response) == 0
    response = _Response()
    response.status = 429
    assert shareable_size(response) == 0
    response.status = 200
    response.headers.replace_header("content-length", str(2 * 1024 * 1024))
    assert shareable_size(response) == 0
    assert successful_json(_REPLY)
    assert not successful_json(_REPLY[:-1])
    assert not successful_json(b'{"error":{"code":"quota"}}')
    assert not successful_json(b'{"output":[1],"status":"incomplete"}')


def test_pending_owner_exception_releases_waiters_and_drops_entry():
    pending = PendingRetries()
    with pytest.raises(OSError):
        with pending.claim(b"key") as (first, owner):
            assert owner
            with pending.claim(b"key") as (second, owner):
                assert first is second and not owner
            raise OSError("disconnect")
    assert second.result(timeout=0) is None
    with pending.claim(b"key") as (next_call, owner):
        assert owner and next_call is not first


@pytest.mark.parametrize("first_result", [_REPLY, b'{"error":"retry"}'])
def test_loopback_overlapping_retries_account_once_per_real_call(tmp_path, monkeypatch, first_result):
    """Exercise the actual HTTP handler, with no paid requests or timing sleeps."""
    joined = Event()
    original_claim = PendingRetries.claim

    @contextmanager
    def track(self, key):
        with original_claim(self, key) as (pending, owner):
            if pending is not None and not owner:
                joined.set()
            yield pending, owner

    monkeypatch.setattr(PendingRetries, "claim", track)
    calls, events = [], []
    monkeypatch.setattr("acco.provider_proxy.record_provider_request",
                        lambda root, **event: events.append(event))

    def open_provider(req, timeout):
        calls.append(req.data)
        if len(calls) == 1:
            assert joined.wait(timeout=5)
            return _Response(first_result)
        return _Response()

    config = ProviderProxyConfig(root=tmp_path, upstream="https://example.test")
    handler = _handler_factory(config, opener=open_provider)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        server.daemon_threads = False
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()

        def dispatch():
            url = f"http://127.0.0.1:{server.server_port}{_PATH}"
            req = Request(url, data=json.dumps(_BODY).encode(), headers=_HEADERS)
            with urlopen(req, timeout=10) as response:
                return response.read()

        try:
            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(lambda _: dispatch(), range(2)))
            assert sorted(results) == sorted([first_result, _REPLY])
            assert len(calls) == (1 if first_result == _REPLY else 2)
            # Even an identical key starts fresh after the first call finishes.
            assert dispatch() == _REPLY
            assert len(calls) == (2 if first_result == _REPLY else 3)
        finally:
            server.shutdown()
            thread.join(timeout=3)
    assert len(events) == len(calls)
