"""Recognize explicit evidence requests and already optimized tool responses."""

import re

_EXACT_TOOLS = frozenset({
    "read", "readfile", "read_file", "read_text_file", "read_multiple_files",
    "get_file_contents", "read_range", "recover_context", "recover",
})
_RECOVERY_MARKER = re.compile(
    r"\[acco (?:recovery:|exact duplicate tool result omitted:).{0,180}?tsr_[a-f0-9]{32}"
)
_RECOVERY_COMMAND = re.compile(
    r"^\s*(?:uvx\s+|python(?:3(?:\.\d+)?)?\s+-m\s+)?(?:\S*[/\\])?"
    r"acco(?:\.exe)?\s+(?:recover|output)\s+"
)


def exact_tool(name: str) -> bool:
    """Recognize file-read and recovery tools, including qualified MCP names."""
    return name.lower().rsplit("__", 1)[-1] in _EXACT_TOOLS


def recovery_command(command: str) -> bool:
    """Match direct ACCO recovery commands, including the ones shown in hook notes."""
    return bool(_RECOVERY_COMMAND.match(command))


def recovery_view(text: str) -> bool:
    """Avoid a second round of compression over an ACCO recovery marker."""
    return bool(_RECOVERY_MARKER.search(text))
