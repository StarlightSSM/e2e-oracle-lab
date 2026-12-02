"""Turn Stage 2 outcomes into analysis tables (PROTOCOL.md §6.3, §8).

  python harness/collect_outcomes.py                    # all eval runs except verify-*
  python harness/collect_outcomes.py --evals 20261210-101500-eval

Reads   research/evaluation/runs/<eval_id>/outcomes.jsonl
        research/evaluation/manual_labels.csv   (optional human overrides, see review.py)
Writes  research/analysis/
          outcomes.csv            one row per (suite x fault): the main-model data
          detection_by_fault.csv  fault x condition counts (also the input of the churn-side bridge)
          failure_types.csv       RQ3: failure-type distribution per condition
          summary.md              counts, exclusions, what to check
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List

HARNESS = Path(__file__).resolve().parent
ROOT = HARNESS.parent
EVAL_RUNS = ROOT / "research" / "evaluation" / "runs"
MANUAL = ROOT / "research" / "evaluation" / "manual_labels.csv"
OUT = ROOT / "research" / "analysis"

sys.path.insert(0, str(HARNESS))
from stage2_rules import primary_detected  # noqa: E402

COLUMNS = [
    "eval_id", "run_id", "suite_id", "scenario_id", "goal_id", "variant", "S", "P", "rep",
    "fault_id", "fault_name", "fault_factor", "primary_analysis", "stage1_label", "executed",
    "outcome", "failure_type", "detected", "detected_sens", "flaky_suite", "first_failure_kind",
    "n_cascade", "n_reach", "needs_review", "manual_override", "n_repairs", "expect_count",
    "total_tokens", "dom_nodes", "interactive_elements",
]


def failure_type(row: Dict[str, Any]) -> str:
    """One label per (suite x fault) for RQ3: where did the pipeline end?"""
    if not row.get("executed"):
        return row.get("outcome") or row.get("stage1_label") or "unknown"
    return row.get("outcome") or "unknown"


def load(evals: List[str]) -> List[Dict[str, Any]]:
    latest: Dict[tuple, Dict[str, Any]] = {}
    for eid in evals:
        meta = json.loads((EVAL_RUNS / eid / "eval.json").read_text(encoding="utf-8"))
        for line in (EVAL_RUNS / eid / "outcomes.jsonl").read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            r["_started"] = meta.get("started_at", "")
            key = (r["run_id"], r["suite_id"], r["fault_id"])
            if key in latest:
                print(f"  NOTE: {key} appears in several eval runs; keeping the latest")
                if latest[key]["_started"] > r["_started"]:
                    continue
            latest[key] = r
    return list(latest.values())


def load_manual() -> Dict[tuple, str]:
    if not MANUAL.exists():
        return {}
    with MANUAL.open(encoding="utf-8-sig", newline="") as f:
        return {(r["run_id"], r["suite_id"], r["fault_id"]): r["final_label"].strip()
                for r in csv.DictReader(f) if (r.get("final_label") or "").strip()}


def write_csv(path: Path, rows: List[Dict[str, Any]], cols: List[str]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in cols})


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--evals", nargs="*", help="eval ids (default: every run except verify-*)")
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()

    evals = args.evals or sorted(p.name for p in EVAL_RUNS.glob("*")
                                 if (p / "outcomes.jsonl").exists() and not p.name.startswith("verify-"))
    if not evals:
        raise SystemExit("no eval runs found - run harness/evaluate.py first "
                         "(verify-* runs are skipped unless named with --evals)")
    print("eval runs:", ", ".join(evals))
    rows = load(evals)
    manual = load_manual()

    for r in rows:
        key = (r["run_id"], r["suite_id"], r["fault_id"])
        r["manual_override"] = None
        if key in manual:
            r["manual_override"], r["outcome"] = manual[key], manual[key]
            r["needs_review"] = False
        r["failure_type"] = failure_type(r)
        if r.get("outcome") == "invalid_on_clean_recheck":
            r["detected"] = None
        else:
            r["detected"] = primary_detected(r.get("outcome"), r.get("stage1_label"))
        r["detected_sens"] = None if r.get("flaky_suite") or r.get("stage1_label") == "flaky" else r["detected"]

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    rows.sort(key=lambda r: (r["fault_id"], r["variant"], r["goal_id"], r["run_id"], r["suite_id"]))
    write_csv(out / "outcomes.csv", rows, COLUMNS)

    # fault x condition table (bridge input: fault_id, condition, detected, missed, no_opportunity)
    agg: Dict[tuple, Counter] = defaultdict(Counter)
    names = {}
    for r in rows:
        k = (r["fault_id"], r["variant"])
        names[r["fault_id"]] = (r.get("fault_name"), r.get("fault_factor"), r.get("primary_analysis"))
        agg[k]["n"] += 1
        ft = r["failure_type"]
        if ft in ("detected", "missed", "no_opportunity"):
            agg[k][ft] += 1
        elif r["detected"] is None:
            agg[k]["excluded"] += 1
        else:
            agg[k]["invalid_or_flaky"] += 1
    det_rows = []
    for (fid, v), c in sorted(agg.items()):
        name, factor, primary = names[fid]
        analysable = c["n"] - c["excluded"]
        reached = c["detected"] + c["missed"]
        det_rows.append({
            "fault_id": fid, "fault_name": name, "fault_factor": factor, "primary_analysis": primary,
            "condition": v, "n": c["n"], "detected": c["detected"], "missed": c["missed"],
            "no_opportunity": c["no_opportunity"], "invalid_or_flaky": c["invalid_or_flaky"],
            "excluded": c["excluded"],
            "p_detect": round(c["detected"] / analysable, 4) if analysable else None,
            "p_miss_given_reached": round(c["missed"] / reached, 4) if reached else None,
        })
    write_csv(out / "detection_by_fault.csv", det_rows, list(det_rows[0].keys()) if det_rows else ["fault_id"])

    # RQ3 failure types per condition
    ft = defaultdict(Counter)
    for r in rows:
        ft[r["variant"]][r["failure_type"]] += 1
    types = sorted({t for c in ft.values() for t in c})
    ft_rows = [{"condition": v, **{t: ft[v][t] for t in types}, "n": sum(ft[v].values())} for v in sorted(ft)]
    write_csv(out / "failure_types.csv", ft_rows, ["condition"] + types + ["n"])

    n_review = sum(bool(r.get("needs_review")) for r in rows)
    excluded = Counter(r["failure_type"] for r in rows if r["detected"] is None)
    primary = [r for r in rows if r.get("primary_analysis")]
    lines = [
        "# Stage 2 결과 요약 (자동 생성)", "",
        f"- eval runs: {', '.join(evals)}",
        f"- (스위트 × 결함) 행: {len(rows)}개, 그중 주분석 결함(F2·F5·F6·F7): {len(primary)}개",
        f"- 사람 판정으로 덮어쓴 행: {sum(1 for r in rows if r['manual_override'])}개",
        f"- 사람 검토 필요(`needs_review`): {n_review}개 → `python harness/review.py sample`",
        f"- 분석 제외(`detected` 결측): {sum(excluded.values())}개 {dict(excluded) if excluded else ''}",
        "", "## 조건별 실패 유형", "",
        "| 조건 | " + " | ".join(types) + " | n |", "|---|" + "---|" * (len(types) + 1),
    ] + ["| " + r["condition"] + " | " + " | ".join(str(r[t]) for t in types) + f" | {r['n']} |" for r in ft_rows]
    if not primary:
        lines += ["", "> 주분석 결함이 아직 없습니다. 지금 표는 파이프라인 점검용이며 H1–H3 검정에 쓰지 않습니다."]
    (out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"wrote {out}: outcomes.csv ({len(rows)} rows), detection_by_fault.csv, failure_types.csv, summary.md")


if __name__ == "__main__":
    main()
