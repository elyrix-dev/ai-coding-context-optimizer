#!/usr/bin/env python3
"""Replay retrieval with counting substitutes for the selector, encoder and counter.

Run this same file against both installations via PYTHONPATH. No network, model
weights or keys are needed. Counts describe separate workloads, never API bills.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from acco.estimate import Counter, estimate_tokens
from acco.repo_index import build_index
from acco.semantic_retrieval import SemanticVectorIndex, _semantic_query_views
from acco.tool_proxy import proxy_read


def smart_reads(root: Path) -> dict:
    """Repeat an explicit lookup, a broad task and the same task after an edit."""
    source = root / "auth.py"
    transcript = root / "session.jsonl"
    original = "\n".join(
        [f"field_{i} = {i}" for i in range(300)]
        + ["def renew_token(session):", "    return rotate(session)"]
        + [f"value_{i} = {i}" for i in range(300)]
    )
    edited = original.replace("rotate(session)", "verify(session)")
    envelope = {"response": json.dumps({"ranges": [{"start": 301, "end": 302}]})}
    delivered = []
    with patch("acco.tool_proxy.request.urlopen") as post:
        post.return_value.__enter__.return_value.read.return_value = json.dumps(envelope).encode()
        for task, content in (
            ("inspect renew_token", original),
            ("locate session renewal logic", original),
            ("locate session renewal logic", edited),
        ):
            source.write_text(content, encoding="utf-8")
            transcript.write_text(json.dumps({"type": "user", "prompt": task}), encoding="utf-8")
            for _ in range(2):
                packet = proxy_read(
                    root, source, content, transcript_path=transcript,
                    enabled=True, target_tokens=900, min_tokens=1000,
                )
                assert packet and "\n".join(content.splitlines()[300:302]) in packet
                delivered.append(estimate_tokens(packet, ".py"))
    return {"reads": len(delivered), "selector_calls": post.call_count,
            "exact_bodies_present": len(delivered), "estimated_tokens": sum(delivered)}


class Encoder:
    """Record local encoding batches without loading a model."""

    def __init__(self):
        self.batches = []

    def encode(self, texts, **_kwargs):
        self.batches.append(len(texts))
        return [[1.0, 0.0] if "invoice" in text else [0.0, 1.0] for text in texts]


def semantic(root: Path) -> dict:
    """Search three chunks twice, then change one chunk at the same location."""
    path = root / "notes.md"
    lines = [f"entry {i}" for i in range(90)]
    lines[32] = "invoice billing"
    query = ("Locate billing records with incorrectly calculated invoice totals. "
             "Verify expired credentials are rejected during account renewal.")
    encoder = Encoder()

    def search():
        idx = build_index(root, persist=False)
        return SemanticVectorIndex(
            root, idx, chunk_lines=30, overlap=0, encoder=encoder,
        ).query(query)

    path.write_text("\n".join(lines), encoding="utf-8")
    initial = search()
    cold = list(encoder.batches)
    assert initial == search()
    warm = encoder.batches[len(cold):]
    lines[32] += " changed"
    path.write_text("\n".join(lines), encoding="utf-8")
    assert search()[0].start_line == initial[0].start_line
    return {"query_views": len(_semantic_query_views(query)), "cold_batches": cold,
            "warm_batches": warm, "edited_batches": encoder.batches[len(cold) + len(warm):]}


def exact_counts() -> dict:
    """Count two distinct inputs twice each with one exact counter."""
    counter = Counter(exact=True, provider="anthropic")
    with patch("acco.estimate.count_tokens_exact", return_value=17) as remote:
        for text in ["first", "second"] * 2:
            assert counter.count(text) == 17
    return {"requests": 4, "count_calls": remote.call_count}


def main():
    """Isolate all state including cached coordinates from real projects."""
    with TemporaryDirectory() as work:
        root = Path(work)
        reads, vectors = root / "reads", root / "semantic"
        reads.mkdir()
        vectors.mkdir()
        with patch.dict(os.environ, {"ACCO_STATE_DIR": str(root / "state"),
                                     "ACCO_RETRIEVAL_CACHE": "1"}):
            print(json.dumps({"smart_reads": smart_reads(reads), "semantic": semantic(vectors),
                              "exact_counts": exact_counts()}, indent=2))


if __name__ == "__main__":
    main()
