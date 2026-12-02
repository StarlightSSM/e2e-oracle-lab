"""Offline self-test for the Stage 2 judgement rules (no app, no LLM, no cost).

Run it whenever stage2_rules.py changes:
  python harness/selftest_eval.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from stage2_rules import failure_kind, final_outcome, primary_detected, run_outcome, test_roles  # noqa: E402

V = lambda label: {"label": label}  # noqa: E731

CASES = [
    # (name, got, want)
    ("fail + reach -> detected", run_outcome(V("oracle_error"), 2), "detected"),
    ("locator fail + reach -> detected", run_outcome(V("execution_failure"), 1), "detected"),
    ("pass + reach -> missed", run_outcome(V("valid"), 3), "missed"),
    ("pass + no reach -> no_opportunity", run_outcome(V("valid"), 0), "no_opportunity"),
    ("fail + no reach -> retry", run_outcome(V("oracle_error"), 0), "retry"),
    ("env error -> retry", run_outcome(V("environment_error"), 5), "retry"),
    ("retry then detected", final_outcome(["retry", "detected"], "oracle_error"), "detected"),
    ("persistent fail w/o reach -> manual", final_outcome(["retry"] * 3, "oracle_error"), "needs_manual_review"),
    ("persistent env -> environment_error", final_outcome(["retry"] * 3, "environment_error"),
     "environment_error"),
    ("6.3 detected", primary_detected("detected", "valid"), 1),
    ("6.3 missed", primary_detected("missed", "valid"), 0),
    ("6.3 no_opportunity", primary_detected("no_opportunity", "valid"), 0),
    ("6.3 never valid (oracle_error)", primary_detected(None, "oracle_error"), 0),
    ("6.3 never valid (execution_failure)", primary_detected(None, "execution_failure"), 0),
    ("6.3 flaky -> 0", primary_detected("detected", "flaky"), 0),
    ("6.3 stage1 env -> excluded", primary_detected(None, "environment_error"), None),
    ("6.3 unresolved manual -> excluded", primary_detected("needs_manual_review", "valid"), None),
    ("6.3 fault-app env -> excluded", primary_detected("environment_error", "valid"), None),
    ("kind: value mismatch", failure_kind(["expect(locator).toHaveText(expected) failed\nExpected: '완료 5'\n"
                                           "Received: '완료 4'\nTimeout: 5000ms"]), "assertion"),
    ("kind: element missing", failure_kind(["Expected: visible\nReceived: <element(s) not found>"]), "locator"),
    ("kind: strict mode", failure_kind(["strict mode violation: getByRole('radio') resolved to 2"]), "locator"),
    ("kind: test timeout", failure_kind(["Test timeout of 30000ms exceeded."]), "timeout"),
    ("cascade roles", [r["role"] for r in test_roles([
        {"title": "a", "status": "expected"}, {"title": "b", "status": "unexpected"},
        {"title": "c", "status": "unexpected"}, {"title": "d", "status": "expected"}])],
     ["passed", "first_failure", "cascade", "passed"]),
]


def main() -> None:
    fails = 0
    for name, got, want in CASES:
        ok = got == want
        fails += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    print(f"{len(CASES) - fails}/{len(CASES)} passed")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
