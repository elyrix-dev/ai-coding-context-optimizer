"""Keep provider-free recovery and savings checks in the normal test suite."""

import json
from pathlib import Path
import subprocess
import sys


def test_replay_measures_all_scenarios_without_credentials():
    """Exercise the packaged hook and provider transformations against local fixtures."""
    script = Path(__file__).resolve().parents[1] / "scripts" / "replay_context_savings.py"
    run = subprocess.run(
        [sys.executable, str(script), "--check"], capture_output=True, text=True, timeout=60,
    )
    assert run.returncode == 0, run.stderr or run.stdout
    report = json.loads(run.stdout)
    assert report["encoding"] == "estimate"
    cases = report["scenarios"]
    assert cases["captured_cli_hooks"]["cases"] == 86
    assert cases["synthetic_dense_json"]["cases"] == 1
    assert cases["synthetic_history"]["cases"] == 6
    assert all(item["delivered_tokens"] < item["raw_tokens"] for item in cases.values())
