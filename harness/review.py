"""Human re-judgement of automatic labels and Cohen's kappa (PROTOCOL.md §6.3).

  python harness/review.py sample            # after collect_outcomes.py
  #  -> research/evaluation/review/review_sheet.csv  (blind: no automatic label)
  #     copy it to review_sheet_r1.csv and review_sheet_r2.csv; each rater fills
  #     `rater_label` independently, opening the spec and the Playwright trace.
  python harness/review.py kappa
  #  -> kappa (rater1 vs rater2, auto vs each rater), disagreements to adjudicate,
  #     and research/evaluation/manual_labels.csv for collect_outcomes.py

Sample = every row flagged needs_review + a random share (default 20%) of the rest.
"""
from __future__ import annotations

import argparse
import csv
import json
import random
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
ANALYSIS = ROOT / "research" / "analysis" / "outcomes.csv"
REVIEW = ROOT / "research" / "evaluation" / "review"
EVAL_RUNS = ROOT / "research" / "evaluation" / "runs"
RUNS = ROOT / "research" / "llm-results" / "runs"
MANUAL = ROOT / "research" / "evaluation" / "manual_labels.csv"
CATALOG = ROOT / "research" / "faults" / "catalog.yaml"

STAGE2_OPTIONS = "detected | missed | no_opportunity | environment_error | unclear"
STAGE1_OPTIONS = "oracle_error | execution_failure | environment_error | unclear"


def read_csv(path: Path) -> List[Dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path: Path, rows: List[Dict[str, object]], cols: List[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def last_execution(path: Path, match: Dict[str, object]) -> Optional[Dict[str, object]]:
    if not path.exists():
        return None
    found = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        e = json.loads(line)
        if all(e.get(k) == v for k, v in match.items()):
            found = e
    return found


def cohen_kappa(a: List[str], b: List[str]) -> Optional[float]:
    n = len(a)
    if n == 0:
        return None
    po = sum(x == y for x, y in zip(a, b)) / n
    ca, cb = Counter(a), Counter(b)
    pe = sum(ca[k] * cb[k] for k in set(ca) | set(cb)) / (n * n)
    return 1.0 if pe == 1 else round((po - pe) / (1 - pe), 4)


def sample(args: argparse.Namespace) -> None:
    import yaml
    if not ANALYSIS.exists():
        raise SystemExit("run harness/collect_outcomes.py first")
    faults = {f["id"]: f for f in yaml.safe_load(CATALOG.read_text(encoding="utf-8"))["faults"]}
    rows = [r for r in read_csv(ANALYSIS) if r["failure_type"] not in ("invalid_on_clean_recheck",)]
    flagged = [r for r in rows if r["needs_review"] == "True"]
    rest = [r for r in rows if r["needs_review"] != "True"]
    rng = random.Random(args.seed)
    extra = rng.sample(rest, k=min(len(rest), round(len(rest) * args.frac)))
    items, key = [], []
    for i, r in enumerate(flagged + extra, 1):
        executed = r["executed"] == "True"
        if executed:
            e = last_execution(EVAL_RUNS / r["eval_id"] / "executions.jsonl",
                               {"purpose": "evaluate", "run_id": r["run_id"], "suite_id": r["suite_id"],
                                "fault": r["fault_id"]})
            spec = f"research/llm-results/runs/{r['run_id']}/specs/" + (e or {}).get("spec", "").split("/")[-1]
            artifacts = f"research/evaluation/runs/{r['eval_id']}/pw-artifacts/"
            auto = r["outcome"]
        else:
            e = last_execution(RUNS / r["run_id"] / "executions.jsonl",
                               {"purpose": "validate", "suite_id": r["suite_id"]})
            spec = f"research/llm-results/runs/{r['run_id']}/specs/" + str((e or {}).get("spec_file", ""))
            artifacts = f"research/llm-results/runs/{r['run_id']}/pw-artifacts/"
            auto = r["stage1_label"]
        f = faults.get(r["fault_id"], {})
        item = f"R{i:03d}"
        items.append({
            "item_id": item, "stage": "stage2" if executed else "stage1", "run_id": r["run_id"],
            "suite_id": r["suite_id"], "fault_id": r["fault_id"] if executed else "",
            "fault_name": f.get("name", "") if executed else "", "fault_example": f.get("example", "") if executed else "",
            "spec_path": spec, "artifacts_dir": artifacts, "n_reach": (e or {}).get("n_reach", ""),
            "reach_where": ";".join((e or {}).get("reach_where", []) or []),
            "error_excerpt": ((e or {}).get("error_excerpt") or "")[:1200],
            "label_options": STAGE2_OPTIONS if executed else STAGE1_OPTIONS,
            "rater_label": "", "rater_note": "",
        })
        key.append({"item_id": item, "run_id": r["run_id"], "suite_id": r["suite_id"], "fault_id": r["fault_id"],
                    "stage": "stage2" if executed else "stage1", "auto_label": auto,
                    "reason": "needs_review" if r in flagged else "random"})
    cols = list(items[0].keys()) if items else ["item_id"]
    write_csv(REVIEW / "review_sheet.csv", items, cols)
    write_csv(REVIEW / "review_key.csv", key, list(key[0].keys()) if key else ["item_id"])
    print(f"{len(items)} items ({len(flagged)} flagged + {len(extra)} random of {len(rest)}) -> "
          f"{REVIEW / 'review_sheet.csv'}\n"
          "copy to review_sheet_r1.csv / review_sheet_r2.csv; raters must not open review_key.csv")


def kappa(args: argparse.Namespace) -> None:
    key = {r["item_id"]: r for r in read_csv(REVIEW / "review_key.csv")}
    r1 = {r["item_id"]: r["rater_label"].strip() for r in read_csv(REVIEW / "review_sheet_r1.csv")}
    r2 = {r["item_id"]: r["rater_label"].strip() for r in read_csv(REVIEW / "review_sheet_r2.csv")}
    ids = [i for i in key if r1.get(i) and r2.get(i)]
    if not ids:
        raise SystemExit("no item has both rater labels yet")
    a, b = [r1[i] for i in ids], [r2[i] for i in ids]
    auto = [key[i]["auto_label"] for i in ids]
    k12, k_a1, k_a2 = cohen_kappa(a, b), cohen_kappa(auto, a), cohen_kappa(auto, b)
    print(f"items rated by both: {len(ids)} / {len(key)}")
    print(f"kappa rater1 vs rater2: {k12}   (target >= 0.8)")
    print(f"kappa auto vs rater1:   {k_a1}")
    print(f"kappa auto vs rater2:   {k_a2}")
    disagree = [i for i in ids if r1[i] != r2[i]]
    if disagree:
        print(f"adjudicate {len(disagree)} disagreements (then put the agreed label in BOTH sheets): "
              + ", ".join(disagree))
    # agreed human labels that differ from the automatic Stage 2 label -> overrides
    overrides = [{"run_id": key[i]["run_id"], "suite_id": key[i]["suite_id"], "fault_id": key[i]["fault_id"],
                  "auto_label": key[i]["auto_label"], "final_label": r1[i], "source": "two raters agreed"}
                 for i in ids if r1[i] == r2[i] and key[i]["stage"] == "stage2"
                 and r1[i] != key[i]["auto_label"] and r1[i] != "unclear"]
    write_csv(MANUAL, overrides, ["run_id", "suite_id", "fault_id", "auto_label", "final_label", "source"])
    (REVIEW / "kappa.json").write_text(json.dumps({
        "n_items": len(key), "n_rated_by_both": len(ids), "kappa_r1_r2": k12, "kappa_auto_r1": k_a1,
        "kappa_auto_r2": k_a2, "disagreements": disagree, "n_overrides": len(overrides)}, indent=2),
        encoding="utf-8")
    print(f"{len(overrides)} overrides -> {MANUAL}; rerun collect_outcomes.py")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sample")
    s.add_argument("--frac", type=float, default=0.2)
    s.add_argument("--seed", type=int, default=20261203)
    sub.add_parser("kappa")
    args = ap.parse_args()
    {"sample": sample, "kappa": kappa}[args.cmd](args)


if __name__ == "__main__":
    main()
