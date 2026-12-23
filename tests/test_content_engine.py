"""Tests for formal content-compression safety contracts."""

from acco.output import SafetyClass, detect_content, process_output, validate_candidate
from acco.output.content_engine import ContentProfile


def test_content_detector_identifies_structured_payloads():
    """Content detection should be independent from the producing command."""
    assert detect_content('{"items":[1,2,3]}').kind == "json"
    assert detect_content(
        "diff --git a/a.py b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
    ).kind == "diff"
    assert detect_content(
        "| name | value |\n|---|---|\n" + "| a | 1 |\n" * 8
    ).kind == "markdown-table"


def test_diff_invariant_rejects_missing_changed_lines():
    """A generic compressor must not lose exact patch additions/deletions."""
    original = "diff --git a/a b/a\n@@ -1 +1 @@\n-old\n+new\n"
    profile = ContentProfile(
        "diff",
        1.0,
        SafetyClass.S4_LOSSY_RECOVERABLE,
    )

    valid, reason = validate_candidate(
        original,
        "diff --git a/a b/a\n@@ -1 +1 @@\n+new\n",
        profile,
    )

    assert valid is False
    assert reason == "changed-diff-lines-missing"


def test_output_result_reports_safety_and_validation():
    """Accepted compression should disclose content type and recovery contract."""
    text = "\n".join(
        [f"2026-01-01 INFO noise {index}" for index in range(160)]
        + ["2026-01-01 ERROR final failure"]
    )

    result = process_output(
        text,
        "unknown-runner",
        exit_code=0,
        min_reduction=0.0,
    )

    assert result.compressed is True
    assert result.content_kind == "log"
    assert result.safety_class == SafetyClass.S4_LOSSY_RECOVERABLE
    assert result.requires_recovery is True
    assert result.validation == "bounded-selective"


def test_unified_diff_preserves_header_like_edits_and_repeated_changes():
    """The two diff paths keep exact edit multiplicity, even for long literals."""
    edits = "+++count\n---count\n+++ b/file\n--- a/file\n" + "+identical\n" * 6 + "+" + "f" * 120 + "\n"
    raw = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,42 +1,49 @@\n"
        + " context\n" * 40 + edits
    )
    for command in ("git diff", "custom-patch"):
        result = process_output(raw, command)
        assert result.compressed
        assert edits in result.text
    for changed in (
        edits.replace("+identical\n", "", 1),
        edits.replace("+++count\n---count", "---count\n+++count"),
        edits.replace("+++ b/file\n", ""),
    ):
        valid, reason = validate_candidate(raw, raw.split(" context")[0] + changed, detect_content(raw))
        assert not valid
        assert reason == "changed-diff-lines-missing"


def test_binary_and_combined_diffs_are_not_clipped():
    """Payloads outside unified text hunks should stay byte-identical."""
    for header in ("diff --git a/a b/a\nGIT binary patch\nliteral 500", "diff --cc a\n@@@ -1 -1 +1 @@@"):
        raw = header + "\n" + " opaque blob\n" * 120
        assert process_output(raw, "git diff").text == raw


def test_table_and_log_views_never_truncate_diagnostic_rows():
    """Late or repeated failure evidence cannot be displaced by earlier rows."""
    for template in ("| {i} | {state} |", "{i},{state}", "{state} task {i}"):
        lines = [template.format(i=i, state="INFO normal") for i in range(150)]
        for index in (60, 117):
            lines[index] = template.format(i=index, state="WARN unique evidence")
        raw = "\n".join(lines)
        result = process_output(raw, "custom-report", exit_code=0, max_lines=30)
        assert result.compressed
        assert result.text.count("WARN unique evidence") == 2

        for i in range(25, 100):
            lines[i] = template.format(i=i, state=f"WARN distinct {i}")
        raw = "\n".join(lines)
        assert process_output(raw, "custom-report", exit_code=0, max_lines=30).text == raw
