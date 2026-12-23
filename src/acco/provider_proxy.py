"""Opt-in local HTTP reverse proxy for provider-request optimization."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import ipaddress
import json
from pathlib import Path
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urljoin, urlparse, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .observability import (
    observability_report,
    prometheus_metrics,
    record_provider_request,
)
from .provider_boundary import SUPPORTED_PROVIDERS
from .provider_retries import PendingRetries, retry_identity, shareable_size, successful_json
from .provider_cost import PROVIDER_MODEL_ROUTING_MODES
from .provider_transform import ProviderTransformResult, transform_provider_request
from .provider_usage import ProviderUsageObserver

_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}
_MAX_REQUEST_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class ProviderProxyConfig:
    """Configure one local provider proxy instance."""

    root: Path
    upstream: str
    provider: str = "auto"
    bind: str = "127.0.0.1"
    port: int = 8765
    compress_schemas: bool = True
    compress_tool_results: bool = True
    deduplicate_history: bool = True
    tool_result_min_tokens: int = 800
    timeout_seconds: float = 120.0
    allow_non_loopback: bool = False
    prefix_tracking: bool = True
    usage_telemetry: bool = True
    model_routing_mode: str = "off"
    model_routing_calibration_file: str = ".acco.routing-calibration.json"
    model_routing_min_savings: float = 0.05
    instance_id: str = ""
    context_budget_total_tokens: int | None = None
    provider_cache_mode: str = "plan"
    provider_cache_expected_reuses: int = 2
    output_holdout_enabled: bool = False
    output_holdout_control_rate: float = 0.10
    output_holdout_mode: str = "normal"
    output_holdout_calibration_file: str = ".acco.output-calibration.json"

    def validate(self) -> ProviderProxyConfig:
        """Reject unsafe binding/upstream combinations before serving."""
        if not 1 <= int(self.port) <= 65535:
            raise ValueError("proxy port must be in 1..65535")
        if self.provider.strip().lower() not in SUPPORTED_PROVIDERS:
            raise ValueError(
                "proxy provider must be one of: "
                + ", ".join(SUPPORTED_PROVIDERS)
            )
        try:
            bind_ip = ipaddress.ip_address(self.bind)
        except ValueError as exc:
            raise ValueError("proxy bind must be an IP address") from exc
        if not bind_ip.is_loopback and not self.allow_non_loopback:
            raise ValueError(
                "provider proxy binds to loopback by default; "
                "pass allow_non_loopback only behind your own access control"
            )
        parsed = urlparse(self.upstream)
        if parsed.scheme not in {"https", "http"} or not parsed.netloc:
            raise ValueError("proxy upstream must be an absolute http(s) URL")
        if parsed.username or parsed.password:
            raise ValueError("proxy upstream URL must not contain credentials")
        if parsed.scheme == "http":
            host = parsed.hostname or ""
            try:
                local = ipaddress.ip_address(host).is_loopback
            except ValueError:
                local = host in {"localhost"}
            if not local:
                raise ValueError("plain HTTP upstream is allowed only for localhost")
        if self.timeout_seconds <= 0:
            raise ValueError("proxy timeout_seconds must be positive")
        if self.model_routing_mode.strip().lower() not in PROVIDER_MODEL_ROUTING_MODES:
            raise ValueError(
                "provider model routing mode must be one of: "
                + ", ".join(PROVIDER_MODEL_ROUTING_MODES)
            )
        if not 0 <= float(self.model_routing_min_savings) <= 1:
            raise ValueError("provider model routing min savings must be between 0 and 1")
        if (
            self.context_budget_total_tokens is not None
            and int(self.context_budget_total_tokens) < 1000
        ):
            raise ValueError("context budget total tokens must be at least 1000")
        if self.provider_cache_mode.strip().lower() not in {"off", "plan", "apply"}:
            raise ValueError("provider_cache_mode must be one of: off, plan, apply")
        if (
            isinstance(self.provider_cache_expected_reuses, bool)
            or int(self.provider_cache_expected_reuses) < 0
        ):
            raise ValueError("provider_cache_expected_reuses must be nonnegative")
        if not 0 < float(self.output_holdout_control_rate) < 1:
            raise ValueError("output_holdout_control_rate must be between 0 and 1")
        if self.output_holdout_mode not in {"terse", "normal", "detailed"}:
            raise ValueError("output_holdout_mode must be terse, normal, or detailed")
        return self


@dataclass(frozen=True)
class TransformedRequest:
    """Serialized provider request plus transformation metadata."""

    body: bytes
    metadata: dict


def transform_request_bytes(
    config: ProviderProxyConfig,
    raw: bytes,
    *,
    content_type: str,
    request_path: str = "",
) -> TransformedRequest:
    """Transform a JSON request body or pass unsupported payloads through."""
    if len(raw) > _MAX_REQUEST_BYTES:
        return TransformedRequest(
            raw,
            {"changed": False, "reason": "request exceeds transform limit"},
        )
    if "json" not in content_type.lower():
        return TransformedRequest(
            raw,
            {"changed": False, "reason": "non-json request"},
        )
    try:
        body = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return TransformedRequest(
            raw,
            {"changed": False, "reason": "invalid json"},
        )
    if not isinstance(body, dict):
        return TransformedRequest(
            raw,
            {"changed": False, "reason": "json body is not an object"},
        )

    result: ProviderTransformResult = transform_provider_request(
        config.root,
        config.provider,
        body,
        request_path=request_path,
        compress_schemas=config.compress_schemas,
        compress_tool_results=config.compress_tool_results,
        deduplicate_history=config.deduplicate_history,
        tool_result_min_tokens=config.tool_result_min_tokens,
        prefix_tracking=config.prefix_tracking,
        model_routing_mode=config.model_routing_mode,
        model_routing_calibration_file=config.model_routing_calibration_file,
        model_routing_min_savings=config.model_routing_min_savings,
        context_budget_total_tokens=config.context_budget_total_tokens,
        provider_cache_mode=config.provider_cache_mode,
        provider_cache_expected_reuses=config.provider_cache_expected_reuses,
        output_holdout_enabled=config.output_holdout_enabled,
        output_holdout_control_rate=config.output_holdout_control_rate,
        output_holdout_mode=config.output_holdout_mode,
        output_holdout_calibration_file=config.output_holdout_calibration_file,
    )
    encoded = (
        json.dumps(
            result.body,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        if result.changed
        else raw
    )
    metadata = result.metadata()
    model = result.body.get("model")
    if isinstance(model, str):
        metadata["request_model"] = model[:160]
    return TransformedRequest(encoded, metadata)


def _upstream_url(base: str, path: str) -> str:
    """Join only the incoming path/query to the configured upstream origin."""
    parsed = urlsplit(path)
    relative = parsed.path.lstrip("/")
    if parsed.query:
        relative += "?" + parsed.query
    normalized = base.rstrip("/") + "/"
    return urljoin(normalized, relative)


class _NoRedirect(HTTPRedirectHandler):
    """Return redirects to the client instead of forwarding credentials elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Disable urllib's automatic cross-origin redirect following."""
        del req, fp, code, msg, headers, newurl
        return None


def _open_upstream(request: Request, timeout: float):
    """Open one upstream request without following provider redirects."""
    return build_opener(_NoRedirect).open(request, timeout=timeout)


def _handler_factory(
    config: ProviderProxyConfig,
    *,
    opener: Callable = _open_upstream,
):
    """Build a request handler bound to one immutable proxy configuration."""

    retries = PendingRetries()

    class Handler(BaseHTTPRequestHandler):
        """Forward one client connection through the fixed proxy configuration."""

        server_version = "AccoProviderProxy/2"

        def log_message(self, format: str, *args) -> None:
            """Keep access logs terse and free of headers/request content."""
            print(
                f"acco proxy: {self.address_string()} "
                + format % args,
                file=sys.stderr,
            )

        def _health(self) -> None:
            """Return content-free local identity for persistent readiness checks."""
            payload = json.dumps(
                {
                    "ok": True,
                    "provider": config.provider,
                    "instance_id": config.instance_id,
                    "root_fingerprint": hashlib.sha256(
                        str(config.root.resolve()).encode()
                    ).hexdigest()[:16],
                },
                separators=(",", ":"),
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _dispatch(self) -> None:
            """Serve ACCO health locally or forward the provider request."""
            if self.command == "GET" and self.path == "/__acco/health":
                self._health()
                return
            if self.command == "GET" and self.path == "/__acco/stats":
                payload = json.dumps(
                    observability_report(config.root),
                    separators=(",", ":"),
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if self.command == "GET" and self.path == "/__acco/metrics":
                payload = prometheus_metrics(config.root).encode()
                self.send_response(200)
                self.send_header(
                    "Content-Type",
                    "text/plain; version=0.0.4; charset=utf-8",
                )
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self._proxy()

        def _proxy(self) -> None:
            """Transform one supported request and stream the upstream response."""
            length_header = self.headers.get("Content-Length")
            if self.command in {"POST", "PUT", "PATCH"} and length_header is None:
                self.send_error(411, "Content-Length required")
                return
            try:
                length = int(length_header or 0)
            except ValueError:
                self.send_error(400, "invalid Content-Length")
                return
            if length < 0 or length > _MAX_REQUEST_BYTES:
                self.send_error(413, "request body too large")
                return
            raw = self.rfile.read(length) if length else b""
            transformed = transform_request_bytes(
                config,
                raw,
                content_type=self.headers.get("Content-Type", ""),
                request_path=self.path,
            ) if raw else TransformedRequest(raw, {"changed": False})

            target = _upstream_url(config.upstream, self.path)
            headers = {
                key: value
                for key, value in self.headers.items()
                if key.lower() not in _HOP_BY_HOP
                and key.lower() not in {"host", "content-length"}
            }
            if transformed.body:
                headers["Content-Length"] = str(len(transformed.body))
            request = Request(
                target,
                data=transformed.body if raw else None,
                headers=headers,
                method=self.command,
            )
            with retries.claim(retry_identity(request, raw)) as (pending, owner):
                if pending is not None and not owner:
                    try:
                        shared = pending.result(timeout=config.timeout_seconds)
                    except FutureTimeout:
                        self.send_error(504, "original request is still in progress")
                        return
                    if shared is not None:
                        response_headers, data = shared
                        self._send_headers(200, response_headers)
                        self.wfile.write(data)
                        return
                self._forward(request, transformed, pending if owner else None)

        def _send_headers(self, status, headers) -> None:
            """Forward end-to-end response headers on both original and joined reads."""
            self.send_response(status)
            for key, value in headers:
                if key.lower() not in _HOP_BY_HOP and key.lower() != "content-length":
                    self.send_header(key, value)
            self.end_headers()

        def _forward(self, request, transformed, pending) -> None:
            """Forward and account for one actual provider dispatch."""
            started = time.perf_counter()
            try:
                response = opener(request, timeout=config.timeout_seconds)
            except HTTPError as exc:
                response = exc
            except OSError as exc:
                meta = transformed.metadata
                request_meta = meta.get("request", {})
                provider = (
                    str(request_meta.get("provider") or config.provider)
                    if isinstance(request_meta, dict)
                    else config.provider
                )
                shape = (
                    str(request_meta.get("shape") or "unknown")
                    if isinstance(request_meta, dict)
                    else "unknown"
                )
                try:
                    record_provider_request(
                        config.root,
                        provider=provider,
                        shape=shape,
                        model=(
                            str(meta.get("request_model"))
                            if meta.get("request_model")
                            else None
                        ),
                        status=502,
                        latency_ms=(time.perf_counter() - started) * 1000.0,
                        changed=bool(meta.get("changed")),
                        original_tokens=int(meta.get("original_tokens", 0) or 0),
                        output_tokens=int(meta.get("output_tokens", 0) or 0),
                        recovery_handles=len(meta.get("recovery_handles", [])),
                    )
                except (OSError, ValueError):
                    pass
                self.send_error(502, f"upstream unavailable: {exc}")
                return

            response_headers = list(response.headers.items())
            self._send_headers(response.status, response_headers)
            capture_size = shareable_size(response) if pending is not None else 0

            request_meta = transformed.metadata.get("request", {})
            provider = (
                str(request_meta.get("provider") or config.provider)
                if isinstance(request_meta, dict)
                else config.provider
            )
            request_shape = (
                str(request_meta.get("shape") or "unknown")
                if isinstance(request_meta, dict)
                else "unknown"
            )
            streaming = bool(
                request_meta.get("streaming")
                if isinstance(request_meta, dict)
                else False
            )
            observer = (
                ProviderUsageObserver(
                    config.root,
                    provider=provider,
                    request_shape=request_shape,
                    streaming=streaming,
                    content_type=response.headers.get("Content-Type", ""),
                    cache_context=(
                        transformed.metadata.get("prefix")
                        if isinstance(transformed.metadata.get("prefix"), dict)
                        else None
                    ),
                    request_model=(
                        str(transformed.metadata.get("request_model"))
                        if transformed.metadata.get("request_model")
                        else None
                    ),
                    output_holdout=(
                        transformed.metadata.get("output_holdout")
                        if isinstance(transformed.metadata.get("output_holdout"), dict)
                        else None
                    ),
                )
                if config.usage_telemetry
                else None
            )
            captured = bytearray()
            try:
                while True:
                    chunk = response.read(64 * 1024)
                    if not chunk:
                        break
                    if capture_size and len(captured) + len(chunk) <= capture_size:
                        captured.extend(chunk)
                    else:
                        capture_size = 0
                    self.wfile.write(chunk)
                    if observer is not None:
                        observer.feed(chunk)
            finally:
                response.close()
            if capture_size and len(captured) == capture_size and successful_json(captured):
                pending.set_result((response_headers, bytes(captured)))
            if observer is not None:
                try:
                    observer.finish()
                except OSError as exc:
                    print(
                        "acco proxy usage telemetry unavailable: "
                        f"{type(exc).__name__}",
                        file=sys.stderr,
                    )

            meta = transformed.metadata
            try:
                record_provider_request(
                    config.root,
                    provider=provider,
                    shape=request_shape,
                    model=(
                        str(meta.get("request_model"))
                        if meta.get("request_model")
                        else None
                    ),
                    status=int(response.status),
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    changed=bool(meta.get("changed")),
                    original_tokens=int(meta.get("original_tokens", 0) or 0),
                    output_tokens=int(meta.get("output_tokens", 0) or 0),
                    recovery_handles=len(meta.get("recovery_handles", [])),
                )
            except (OSError, ValueError):
                pass
            if meta.get("changed"):
                routing = meta.get("model_routing") or {}
                route_text = (
                    f"; model={routing.get('from_model')}->{routing.get('to_model')}"
                    if routing.get("applied")
                    else ""
                )
                print(
                    "acco proxy transform: "
                    f"{meta.get('original_tokens', 0)} -> "
                    f"{meta.get('output_tokens', 0)} estimated tokens; "
                    f"dedup={meta.get('deduplicated_segments', 0)}; "
                    f"recoveries={len(meta.get('recovery_handles', []))}"
                    f"{route_text}",
                    file=sys.stderr,
                )

        do_POST = _dispatch
        do_PUT = _dispatch
        do_PATCH = _dispatch
        do_GET = _dispatch
        do_DELETE = _dispatch
        do_OPTIONS = _dispatch
        do_HEAD = _dispatch

    return Handler


def run_provider_proxy(config: ProviderProxyConfig) -> None:
    """Run the local provider proxy until interrupted."""
    config = config.validate()
    server = ThreadingHTTPServer(
        (config.bind, config.port),
        _handler_factory(config),
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
