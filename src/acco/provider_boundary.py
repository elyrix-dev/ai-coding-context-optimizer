"""Provider-shape detection and retrieval-first historical context traversal."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
import json
from typing import Any

from .output.protected import exact_tool, recovery_command, recovery_view

SUPPORTED_PROVIDERS = ("auto", "generic", "anthropic", "openai", "gemini")


@dataclass(frozen=True)
class ProviderRequestProfile:
    """Describe one provider request without storing request content."""

    provider: str
    shape: str
    streaming: bool

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe request profile."""
        return {
            "provider": self.provider,
            "shape": self.shape,
            "streaming": self.streaming,
        }


def detect_provider_request(
    provider: str,
    body: dict,
    *,
    path: str = "",
) -> ProviderRequestProfile:
    """Resolve provider and request shape from explicit config, path, and structure."""
    configured = str(provider or "auto").strip().lower()
    if configured not in SUPPORTED_PROVIDERS:
        raise ValueError(
            "provider must be one of: " + ", ".join(SUPPORTED_PROVIDERS)
        )
    lowered_path = path.lower()

    inferred = configured
    if configured == "auto":
        if "/messages" in lowered_path or "anthropic-version" in lowered_path:
            inferred = "anthropic"
        elif (
            "/chat/completions" in lowered_path
            or "/responses" in lowered_path
            or "openai" in lowered_path
        ):
            inferred = "openai"
        elif (
            ":generatecontent" in lowered_path
            or ":streamgeneratecontent" in lowered_path
            or "/models/" in lowered_path and "generatecontent" in lowered_path
        ):
            inferred = "gemini"
        elif isinstance(body.get("contents"), list):
            inferred = "gemini"
        elif isinstance(body.get("messages"), list):
            inferred = (
                "anthropic"
                if "system" in body and isinstance(body.get("max_tokens"), int)
                else "openai"
            )
        elif "input" in body:
            inferred = "openai"
        else:
            inferred = "generic"

    if inferred == "anthropic":
        shape = "anthropic-messages"
    elif inferred == "openai":
        if "/chat/completions" in lowered_path or isinstance(body.get("messages"), list):
            shape = "openai-chat"
        elif "/responses" in lowered_path or "input" in body:
            shape = "openai-responses"
        else:
            shape = "openai-generic"
    elif inferred == "gemini":
        shape = "gemini-generate-content"
    else:
        shape = "generic-json"

    streaming = bool(body.get("stream"))
    if inferred == "gemini" and ":streamgeneratecontent" in lowered_path:
        streaming = True
    return ProviderRequestProfile(inferred, shape, streaming)


def latest_user_text(body: dict, profile: ProviderRequestProfile) -> str:
    """Extract bounded user focus text without treating it as transformable context."""
    if profile.provider == "gemini":
        contents = body.get("contents")
        if isinstance(contents, list):
            for item in reversed(contents):
                if not isinstance(item, dict) or item.get("role") not in {None, "user"}:
                    continue
                parts = item.get("parts")
                if not isinstance(parts, list):
                    continue
                text = " ".join(
                    str(part.get("text"))
                    for part in parts
                    if isinstance(part, dict) and isinstance(part.get("text"), str)
                )
                if text:
                    return text[:2000]
        return ""

    candidates = body.get("messages")
    if isinstance(candidates, list):
        for item in reversed(candidates):
            if not isinstance(item, dict) or item.get("role") != "user":
                continue
            content = item.get("content")
            if isinstance(content, str):
                return content[:2000]
            if isinstance(content, list):
                parts = [
                    block.get("text")
                    for block in content
                    if isinstance(block, dict) and isinstance(block.get("text"), str)
                ]
                if parts:
                    return " ".join(parts)[:2000]

    value = body.get("input")
    if isinstance(value, str):
        return value[:2000]
    if isinstance(value, list):
        for item in reversed(value):
            if not isinstance(item, dict) or item.get("role") != "user":
                continue
            content = item.get("content")
            if isinstance(content, str):
                return content[:2000]
            if isinstance(content, list):
                parts = [
                    block.get("text")
                    for block in content
                    if isinstance(block, dict) and isinstance(block.get("text"), str)
                ]
                if parts:
                    return " ".join(parts)[:2000]
    return ""


def iter_gemini_function_response_strings(value: Any):
    """Yield mutable parent/key pairs for long string leaves in Gemini responses."""
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, str):
                yield value, key
            elif isinstance(item, (dict, list)):
                yield from iter_gemini_function_response_strings(item)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            if isinstance(item, str):
                yield value, index
            elif isinstance(item, (dict, list)):
                yield from iter_gemini_function_response_strings(item)


def gemini_function_responses(body: dict):
    """Yield Gemini function-response payload objects from historical contents."""
    contents = body.get("contents")
    if not isinstance(contents, list):
        return
    for content in contents:
        if not isinstance(content, dict):
            continue
        parts = content.get("parts")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict):
                continue
            response = part.get("functionResponse")
            if isinstance(response, dict) and "response" in response:
                yield response, "response"


def _tool_identity(name: str, arguments: Any) -> str:
    """Protect direct shell recovery requests without recording tool arguments."""
    if name.lower() in {"bash", "shell", "exec_command", "run_shell_command", "terminal"}:
        if isinstance(arguments, str) and "acco" in arguments:
            try:
                arguments = json.loads(arguments)
            except (ValueError, RecursionError):
                pass
        if isinstance(arguments, dict):
            arguments = arguments.get("command") or arguments.get("cmd")
        if isinstance(arguments, str) and recovery_command(arguments):
            return "recover_context"
    return name[:96]


def _tool_name_index(body: dict) -> dict[str, str]:
    """Map provider tool-call ids to bounded stable tool names."""
    names: dict[str, str] = {}
    messages = body.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_use":
                        call_id = block.get("id")
                        name = block.get("name")
                        if isinstance(call_id, str) and isinstance(name, str):
                            names[call_id] = _tool_identity(name, block.get("input"))
            calls = message.get("tool_calls")
            if isinstance(calls, list):
                for call in calls:
                    if not isinstance(call, dict):
                        continue
                    call_id = call.get("id")
                    function = call.get("function")
                    name = function.get("name") if isinstance(function, dict) else None
                    if isinstance(call_id, str) and isinstance(name, str):
                        names[call_id] = _tool_identity(name, function.get("arguments"))
    input_items = body.get("input")
    if isinstance(input_items, list):
        for item in input_items:
            if not isinstance(item, dict) or item.get("type") != "function_call":
                continue
            call_id = item.get("call_id") or item.get("id")
            name = item.get("name")
            if isinstance(call_id, str) and isinstance(name, str):
                names[call_id] = _tool_identity(name, item.get("arguments"))
    return names


@dataclass(frozen=True)
class ToolText:
    """Reference one explicit tool string on a private request copy."""

    parent: dict | list = field(repr=False)
    key: str | int
    name: str

    @property
    def text(self) -> str:
        """Read the current value, including any earlier exact deduplication."""
        return self.parent[self.key]

    def replace(self, text: str) -> None:
        """Update only the tool string, leaving call identifiers and structure intact."""
        self.parent[self.key] = text

    @property
    def protected(self) -> bool:
        """Keep explicit source reads, recovery replies and prior ACCO views intact."""
        return exact_tool(self.name) or recovery_view(self.text)


def tool_texts(body: dict, profile: ProviderRequestProfile) -> Iterator[ToolText]:
    """Traverse tool outputs once for budgeting, deduplication and compression.

    Explicit error responses must stay available for the next action. User and
    assistant prose, images and executable tool arguments never enter this stream.
    """
    names = _tool_name_index(body)

    def name(call_id: Any, fallback: str) -> str:
        """Resolve bounded tool names across chat and Responses APIs."""
        return names.get(call_id, fallback) if isinstance(call_id, str) else fallback

    messages = body.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict) or message.get("is_error"):
                continue
            content = message.get("content")
            if message.get("role") == "tool" and isinstance(content, str):
                fallback = str(message.get("name") or "openai-tool")
                yield ToolText(message, "content", name(message.get("tool_call_id"), fallback))
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_result" or block.get("is_error"):
                    continue
                tool = name(block.get("tool_use_id"), str(block.get("name") or "anthropic-tool"))
                result = block.get("content")
                if isinstance(result, str):
                    yield ToolText(block, "content", tool)
                elif isinstance(result, list):
                    for part in result:
                        if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                            yield ToolText(part, "text", tool)

    items = body.get("input")
    if isinstance(items, list):
        for item in items:
            if (
                isinstance(item, dict)
                and item.get("type") in {"function_call_output", "tool_result"}
                and isinstance(item.get("output"), str)
                and not item.get("is_error")
                and item.get("status") != "failed"
            ):
                call_id = item.get("call_id") or item.get("tool_call_id")
                yield ToolText(item, "output", name(call_id, str(item.get("name") or "openai-response-tool")))

    if profile.provider == "gemini":
        for parent, key in gemini_function_responses(body):
            tool = str(parent.get("name") or "gemini-function")
            result = parent[key]
            if isinstance(result, str):
                yield ToolText(parent, key, tool)
            elif isinstance(result, (dict, list)):
                if isinstance(result, dict) and result.get("error"):
                    continue
                for container, index in iter_gemini_function_response_strings(result):
                    yield ToolText(container, index, tool)
