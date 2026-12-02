"""Stage 2 judgement rules (PROTOCOL.md §6.2-§6.3), kept free of I/O so they can be
self-tested without the app or an LLM (see selftest_eval.py).

Evaluation-stage labels for one (frozen suite x fault) pair:

  detected            failed on the fault app AND the fault code was reached
  missed              passed on the fault app although the fault code was reached
  no_opportunity      passed and the fault code was never reached
  needs_manual_review failed, no reach record, still failing after re-runs
  environment_error   app/browser problem that did not go away after re-runs

Suites that never became valid in Stage 1 are not executed; their Stage 1 label
(oracle_error, execution_failure, environment_error) is carried into the analysis.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

EVAL_LABELS = ("detected", "missed", "no_opportunity", "needs_manual_review", "environment_error")

# Stage 1 outcomes that make a suite eligible for Stage 2 execution.
EXECUTABLE_STAGE1 = ("valid", "flaky")

# variant -> (state dependency S, cross-page interaction P), PROTOCOL.md §2
VARIANT_FACTORS = {"A": (0, 0), "B": (1, 0), "C": (0, 1), "D": (1, 1)}


def run_outcome(verdict: Dict[str, Any], n_reach: int) -> str:
    """Classify ONE execution on the fault app.

    Returns a provisional label; "retry" means PROTOCOL asks for a re-run
    (failure without reach, or an environment problem)."""
    label = verdict.get("label")
    if label == "environment_error":
        return "retry"
    passed = label == "valid"
    if passed:
        return "missed" if n_reach > 0 else "no_opportunity"
    # any non-environment failure on the fault app (assertion or locator) counts as a failure
    return "detected" if n_reach > 0 else "retry"


def final_outcome(attempts: List[str], last_verdict_label: Optional[str]) -> str:
    """Resolve the label after all attempts (each item is a run_outcome result)."""
    for a in attempts:
        if a != "retry":
            return a
    if last_verdict_label == "environment_error":
        return "environment_error"
    return "needs_manual_review"


NOT_FOUND = ("element(s) not found", "resolved to 0 elements")
LOCATOR = NOT_FOUND + ("strict mode violation", "waiting for", "not visible", "not attached")


def failure_kind(messages: Iterable[str]) -> str:
    """What kind of failure ONE test had: assertion | locator | timeout | other.

    'assertion' = an expect() compared a real element and got a different value,
    the clearest evidence that the test observed the fault."""
    text = "\n".join(messages or [])
    if "Expected" in text and "Received" in text and not any(p in text for p in NOT_FOUND):
        return "assertion"
    if any(p in text for p in LOCATOR):
        return "locator"
    if "timeout" in text.lower() or "timed out" in text:
        return "timeout"
    return "other"


def test_roles(tests: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Per-test roles inside one suite file (PROTOCOL §6.2, cascade rule).

    The first failing test is attributed to the fault; later failures in the same
    file may come from state the interrupted test did not clean up -> 'cascade'."""
    roles = []
    seen_failure = False
    for t in tests:
        failed = t.get("status") not in ("expected", "skipped")
        if not failed:
            role = "passed" if t.get("status") == "expected" else "skipped"
        elif not seen_failure:
            role, seen_failure = "first_failure", True
        else:
            role = "cascade"
        roles.append({"title": t.get("title"), "status": t.get("status"), "role": role,
                      "failure_kind": failure_kind(t.get("errors") or []) if failed else None})
    return roles


def primary_detected(outcome: str, stage1_label: str) -> Optional[int]:
    """Main-analysis outcome variable `detected` (PROTOCOL §6.3).

    1 = detected; 0 = missed, no_opportunity, flaky suites, suites that never became
    valid (oracle_error, execution_failure); None = excluded (environment_error,
    unresolved manual review)."""
    if stage1_label == "environment_error":
        return None
    if stage1_label not in EXECUTABLE_STAGE1:
        return 0
    if stage1_label == "flaky":
        return 0
    if outcome == "detected":
        return 1
    if outcome in ("missed", "no_opportunity"):
        return 0
    return None
