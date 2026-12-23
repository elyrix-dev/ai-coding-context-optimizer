"""Measure model-facing text on local fixtures without calling a model provider."""

from __future__ import annotations

import argparse
from collections.abc import Callable
import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest.mock import patch

from evaluate_cli_output_real_archive import _extract_verified
from evaluate_cli_output_real_corpus import _load_and_verify

from acco.estimate import estimate_tokens
from acco.hook import run_post
from acco.output.text import critical_lines
from acco.output_store import retrieve
from acco.provider_transform import transform_provider_request
from acco.recovery import RecoveryStore

BENCHMARKS = Path(__file__).resolve().parents[1] / "benchmarks"
Counter = Callable[[str], int]


def _serialize(value: object) -> str:
    """Use one wire representation for both request copies."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _measure(before: int, after: int, cases: int, violations: list[str]) -> dict:
    """Return separate token and evidence metrics with no billing extrapolation."""
    return {
        "cases": cases,
        "raw_tokens": before,
        "delivered_tokens": after,
        "reduction_percent": round(100 * (1 - after / before), 2),
        "violations": violations,
    }


def _hook(root: Path, command: str, raw: str, code: int) -> tuple[str, bool]:
    """Run the actual hook and verify both recovery paths before scoring its notes."""
    _, response = run_post({
        "cwd": str(root), "tool_name": "Bash", "tool_input": {"command": command},
        "tool_response": {
            "stdout": raw, "stderr": "", "exit_code": code,
            "isImage": False, "interrupted": False,
        },
    })
    updated = (response or {}).get("hookSpecificOutput", {}).get("updatedToolOutput")
    if updated is None:
        return raw, True
    view = updated["stdout"]
    handle = re.search(r"tsr_[0-9a-f]{32}", view)
    page = re.search(r"acco output ([0-9a-f]{32})", view)
    if not handle or not page:
        return view, False
    recovered = RecoveryStore(root).get(handle[0]).payload == raw.encode()
    paged = retrieve(page[1], limit=2000) == raw
    # Keep both markers in the count. Only the random page ID varies per run.
    stable_id = hashlib.sha256(raw.encode()).hexdigest()[:32]
    return view.replace(page[1], stable_id), recovered and paged


def _captures(root: Path, count: Counter) -> dict:
    """Replay the three immutable CLI corpora as independent first reads."""
    before = after = cases = changed = 0
    violations = []
    for version in (1, 2, 3):
        folder = BENCHMARKS / f"cli-output-real-v{version}"
        if version == 2:
            extracted = root / "archive"
            _extract_verified(folder / "corpus.zip", folder / "freeze.json", extracted)
            folder = extracted
        _, records = _load_and_verify(folder)
        for case, raw in records:
            cases += 1
            view, recovered = _hook(root, case["command"], raw, case["exit_code"])
            before += count(raw)
            after += count(view)
            changed += int(view != raw)
            present = {line.strip() for line in view.splitlines()}
            required = critical_lines(raw)
            if case["exit_code"] and "docker" in case["command"]:
                required.extend(
                    line for line in raw.splitlines()
                    if ">>>" in line or re.match(r"^Dockerfile[^:]*:\d+", line)
                )
            if not recovered or any(line.strip() not in present for line in required):
                violations.append(f"v{version}/{case['id']}")
    return {**_measure(before, after, cases, violations), "changed_cases": changed}


def _dense(root: Path, count: Counter) -> dict:
    """Check all values, ordering and duplicates in a synthetic minified API response."""
    rows = [
        {"repository_path": f"src/package_{i // 12}/module_{i}.ts",
         "diagnostic_count": i % 4, "validation_passed": i != 147,
         "last_failure_message": None if i != 147 else "missing export"}
        for i in range(300)
    ]
    rows[197] = rows[196]
    raw = _serialize(rows)
    view, recovered = _hook(root, "export-checks", raw, 0)
    decoded = json.loads(view.splitlines()[0])
    if isinstance(decoded, dict) and "_acco_columns" in decoded:
        decoded = [
            dict(zip(decoded["_acco_columns"], row, strict=True))
            for row in decoded["_acco_rows"]
        ]
    violations = []
    if not recovered or _serialize(decoded) != raw:
        violations.append("record round trip")
    return _measure(count(raw), count(view), 1, violations)


def _history(root: Path, count: Counter) -> dict:
    """Replay six requests with four identical and two distinct synthetic tool results."""
    messages = [{"role": "user", "content": "Check the package manifest after each build."}]
    before = after = 0
    prior = []
    violations = []
    for turn, revision in enumerate((0, 0, 1, 0, 2, 0)):
        raw = " ".join(f"module-{i}@1.0.{revision}" for i in range(300))
        call = {
            "id": f"call_{turn}", "type": "function",
            "function": {"name": "list_packages", "arguments": "{}"},
        }
        messages.extend([
            {"role": "assistant", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": call["id"], "content": raw},
            {"role": "user", "content": f"Check build {turn + 1}."},
        ])
        request = {"model": "fixture", "messages": messages}
        result = transform_provider_request(root, "openai", request)
        before += count(_serialize(request))
        after += count(_serialize(result.body))
        visible = result.body["messages"]
        if visible[:len(prior)] != prior:
            violations.append(f"prefix changed at turn {turn + 1}")
        prior = visible
        restored = []
        for message in visible:
            if message["role"] == "tool":
                handle = re.search(r"tsr_[0-9a-f]{32}", message["content"])
                if handle:
                    original = RecoveryStore(root).get(handle[0]).payload.decode()
                    message = {**message, "content": original}
            restored.append(message)
        if restored != messages:
            violations.append(f"request recovery at turn {turn + 1}")
    return _measure(before, after, 6, violations)


def main() -> int:
    """Run provider-free replays with isolated state and an optional local tokenizer."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--encoding", choices=["estimate", "o200k_base", "cl100k_base"], default="estimate")
    parser.add_argument("--check", action="store_true", help="fail on lost evidence or missed targeted reductions")
    args = parser.parse_args()
    count = estimate_tokens
    if args.encoding != "estimate":
        import tiktoken

        tokenizer = tiktoken.get_encoding(args.encoding)

        def count(text: str) -> int:
            """Count ordinary fixture text locally."""
            return len(tokenizer.encode_ordinary(text))

    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        # Isolate all ACCO overrides, including the project config search.
        env = {k: v for k, v in os.environ.items() if not k.startswith("ACCO_")}
        env["ACCO_STATE_DIR"] = str(root / "state")
        (root / ".acco.toml").write_text("", encoding="utf-8")
        with patch.dict(os.environ, env, clear=True):
            results = {
                "captured_cli_hooks": _captures(root, count),
                "synthetic_dense_json": _dense(root, count),
                "synthetic_history": _history(root, count),
            }
    print(json.dumps({"encoding": args.encoding, "scenarios": results}, indent=2))
    if args.check and any(
        item["violations"] or item["delivered_tokens"] >= item["raw_tokens"]
        for item in results.values()
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
