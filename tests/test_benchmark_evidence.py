from acco.benchmark import _publishability_issues, task_definition_hash


def _manifest(task_count=20, trials=3):
    tasks = [
        {
            "id": f"task-{n}",
            "repository": "repo",
            "revision": "a" * 40,
            "prompt_sha256": f"{n:064x}"[-64:],
            "verifier": [["pytest", "-q", f"tests/test_{n}.py"]],
        }
        for n in range(task_count)
    ]
    manifest = {
        "suite_version": 1,
        "protocol": {
            "task_definitions_frozen": True,
            "condition_order_randomized": True,
            "independent_verification": True,
            "history_isolated": True,
            "hidden_tests_after_agent": True,
            "frozen_at": "2026-09-19T00:00:00Z",
            "task_definition_sha256": "",
        },
        "design": {
            "trials_per_task": trials,
            "condition_order_seed": 1729,
        },
        "tasks": tasks,
    }
    manifest["protocol"]["task_definition_sha256"] = task_definition_hash(manifest)
    runs = []
    for task in tasks:
        for trial in range(1, trials + 1):
            for condition in ("baseline", "enabled"):
                runs.append({
                    "task": task["id"],
                    "trial": trial,
                    "condition": condition,
                    "revision": task["revision"],
                    "model": "exact-model-id",
                    "prompt_sha256": task["prompt_sha256"],
                    "manual_intervention": False,
                })
    return manifest, runs


def test_publishability_gate_accepts_20_tasks_with_three_trials():
    manifest, runs = _manifest()
    assert _publishability_issues(manifest, runs) == []


def test_missing_frozen_trial_blocks_evidence_even_above_minimum():
    """Dropping the last pair from four repeats cannot pass as a complete study."""
    manifest, runs = _manifest(trials=4)
    issues = _publishability_issues(manifest, runs[:-2])
    assert any("expected 4 frozen trials" in issue for issue in issues)


def test_publishability_gate_rejects_small_or_unfrozen_evidence():
    manifest, runs = _manifest(task_count=19, trials=2)
    manifest["protocol"]["condition_order_randomized"] = False

    issues = _publishability_issues(manifest, runs)

    assert any("at least 20" in issue for issue in issues)
    assert any("at least 3" in issue for issue in issues)
    assert any("condition_order_randomized" in issue for issue in issues)


def test_task_definition_hash_changes_when_verifier_changes():
    manifest, _runs = _manifest()
    before = task_definition_hash(manifest)
    manifest["tasks"][0]["verifier"][0].append("--maxfail=1")
    after = task_definition_hash(manifest)

    assert before != after


def test_strict_gate_rejects_offsetting_successes_and_still_prints_json(tmp_path, capsys):
    """Improving another task cannot hide a lost baseline success in strict mode."""
    import json
    from acco.cli import main

    manifest, runs = _manifest()
    manifest["runs"] = runs
    rates = tmp_path / "rates.json"
    rates.write_text(json.dumps({"exact-model-id": {
        "input": 1, "output": 5, "cache_read": 0.1, "cache_write_5m": 1.25, "cache_write_1h": 2,
    }}))
    path = tmp_path / "runs.json"
    for i, run in enumerate(runs):
        filename = f"transcript-{i}.jsonl"
        usage = {"input_tokens": 800 if run["condition"] == "baseline" else 400, "output_tokens": 50}
        message = {"id": str(i), "model": run["model"], "content": [], "usage": usage}
        (tmp_path / filename).write_text(json.dumps({"type": "assistant", "message": message}) + "\n")
        run.update(seconds=1, success=True, transcripts=[filename], validation="pytest -q")
    path.write_text(json.dumps(manifest))
    command = ["benchmark", str(path), "--rates", str(rates)]
    assert main([*command, "--require-savings"]) == 0
    assert json.loads(capsys.readouterr().out)["evidence"]["savings_gate"]["passed"]

    runs[1]["success"] = False  # enabled drops one baseline success
    runs[6]["success"] = False  # a different task gains one
    path.write_text(json.dumps(manifest))
    assert main([*command, "--require-savings"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["comparison"]["delta"]["success_rate_change"] == 0
    gate = result["evidence"]["savings_gate"]
    assert gate["regressed_pairs"] == 1
    assert gate["failures"] == ["lost_baseline_success"]
    assert main([*command, "--require-publishable"]) == 0


def test_strict_gate_requires_both_reductions_and_defined_intervals():
    """Point estimates and zero-cost or unsolved runs cannot substitute for evidence."""
    from acco.benchmark import _savings_gate

    comparison = {
        "outcomes": {"regressed_tasks": [], "both_success": 0},
        "delta": {"total_token_reduction": 0.2, "cost_reduction": -0.01, "cost_per_success_reduction": None},
        "confidence": {"intervals": {
            "total_token_reduction": [0.0, 0.3], "cost_reduction": [-0.1, 0.02],
            "cost_per_success_reduction": None,
        }},
    }
    result = _savings_gate(comparison, ["not frozen"])
    assert not result["passed"]
    assert result["failures"] == [
        "invalid_protocol", "no_shared_success", "unsupported_total_token_reduction",
        "unsupported_cost_reduction", "unsupported_cost_per_success_reduction",
    ]
