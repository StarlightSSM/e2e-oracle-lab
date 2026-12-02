"""Stage 2 of the experiment: run frozen Stage 1 suites on fault-injected apps and
label each (suite x fault) pair as detected / missed / no_opportunity
(PROTOCOL.md §5 Stage 2, §6.2). No LLM is called here, so it costs nothing.

Two ways to run (from the StudyFlow root):

  # A) attached: the app is already running with ONE variant + fault + reach log
  #    (docs/RUNNING.md §4). Evaluates every suite of that variant.
  python harness/evaluate.py --runs pilot-g2-B-001

  # B) managed: start/stop backend+frontend for every (variant, fault) pair the
  #    runs need. Ports 3000/5173 must be free. Each suite is first re-checked on
  #    the clean app of its variant (detected requires "passes on the clean app").
  python harness/evaluate.py --runs pilot-g2-A-001 pilot-g2-B-001 --manage-servers

  # show what would run (variants x implemented faults) and exit
  python harness/evaluate.py --runs pilot-g2-B-001 --plan

Results go to research/evaluation/runs/<eval_id>/:
  eval.json         environment, app commit, Stage 1 runs used, server switches per pair
  executions.jsonl  one line per Playwright run (attempt, verdict, reach records, test roles)
  outcomes.jsonl    one line per (suite x fault): final label + everything the analysis needs
  reach-*.jsonl     raw reach logs (managed mode; git-ignored)
Then: python harness/collect_outcomes.py  ->  research/analysis/*.csv
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import platform
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

HARNESS = Path(__file__).resolve().parent
ROOT = HARNESS.parent
TESTS = ROOT / "tests"
RUNS = ROOT / "research" / "llm-results" / "runs"
SCENARIOS = ROOT / "research" / "scenarios"
CATALOG = ROOT / "research" / "faults" / "catalog.yaml"
EVAL_RUNS = ROOT / "research" / "evaluation" / "runs"
EVAL_VERSION = "0.1.0"

sys.path.insert(0, str(HARNESS))
from playwright_runner import NPX, _collect, classify, run_playwright  # noqa: E402
from servers import AppServers, frontend_switches, listening_pids, kill_tree, port_in_use  # noqa: E402
from stage2_rules import (EXECUTABLE_STAGE1, VARIANT_FACTORS, final_outcome,  # noqa: E402
                          run_outcome, test_roles)


# ---------------------------------------------------------------- utilities
def now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def scrub(text: str) -> str:
    """Replace the local checkout path with <root> (results are committed to a public repo)."""
    root = str(ROOT)
    for r in (root.replace("\\", "\\\\"), root, root.replace("\\", "/")):
        text = text.replace(r, "<root>")
    return text


def append_jsonl(path: Path, obj: Dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(scrub(json.dumps(obj, ensure_ascii=False)) + "\n")


def write_meta(path: Path, meta: Dict[str, Any]) -> None:
    path.write_text(scrub(json.dumps(meta, ensure_ascii=False, indent=2)), encoding="utf-8")


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def cmd_out(args: List[str], cwd: Optional[Path] = None) -> str:
    try:
        return subprocess.run(args, cwd=str(cwd) if cwd else None, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=60).stdout.strip()
    except Exception as e:  # noqa: BLE001
        return f"unavailable ({type(e).__name__})"


def http_json(url: str, timeout: float = 5.0) -> Optional[Dict[str, Any]]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:  # noqa: S310 - local URL
            return json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def reset_app(api: str) -> None:
    req = urllib.request.Request(api + "/reset", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310 - local URL
            if r.status != 204:
                raise SystemExit(f"DB reset failed: HTTP {r.status}")
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001
        raise SystemExit(f"DB reset failed: {e}")


class ReachReader:
    """Reads only the reach lines appended since the last mark()."""

    def __init__(self, path: Path) -> None:
        self.path, self.offset = path, 0

    def mark(self) -> None:
        self.offset = self.path.stat().st_size if self.path.exists() else 0

    def new_records(self, fault: str) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        with self.path.open("rb") as f:
            f.seek(self.offset)
            chunk = f.read().decode("utf-8", errors="replace")
        recs = []
        for line in chunk.splitlines():
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("fault") == fault:
                recs.append(r)
        return recs


# ------------------------------------------------------------ data loading
def load_catalog() -> Dict[str, Dict[str, Any]]:
    data = yaml.safe_load(CATALOG.read_text(encoding="utf-8"))
    return {f["id"]: f for f in data["faults"]}


def load_scenarios() -> Dict[str, Dict[str, Any]]:
    out = {}
    for p in SCENARIOS.glob("*.json"):
        sc = json.loads(p.read_text(encoding="utf-8"))
        out[sc["scenario_id"]] = sc
    return out


def load_suites(run_ids: List[str]) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    scenarios = load_scenarios()
    suites, metas = [], {}
    for rid in run_ids:
        rdir = RUNS / rid
        if not (rdir / "suites.jsonl").exists():
            raise SystemExit(f"no Stage 1 results for run {rid!r} ({rdir / 'suites.jsonl'})")
        metas[rid] = json.loads((rdir / "run.json").read_text(encoding="utf-8"))
        validated = {e["spec_file"]: e.get("code_sha256") for e in read_jsonl(rdir / "executions.jsonl")
                     if e.get("purpose") == "validate" and e.get("spec_file")}
        for s in read_jsonl(rdir / "suites.jsonl"):
            sc = scenarios.get(s["scenario_id"], {})
            s = dict(s)
            s["goal_id"] = sc.get("goal_id") or s["scenario_id"].split("-")[0]
            s["run_dir"] = rdir
            s["expected_sha"] = validated.get(s.get("frozen_spec"))
            suites.append(s)
    return suites, metas


def plan_pairs(suites: List[Dict[str, Any]], catalog: Dict[str, Dict[str, Any]],
               faults: Optional[List[str]], variants: Optional[List[str]],
               include_unimplemented: bool) -> List[Tuple[str, str]]:
    present = sorted({s["variant"] for s in suites if s.get("variant")})
    pairs = []
    for v in present:
        if variants and v not in variants:
            continue
        for fid, f in catalog.items():
            if faults and fid not in faults:
                continue
            if v not in (f.get("applicable_variants") or []):
                continue
            if f.get("status") != "implemented" and not include_unimplemented:
                continue
            pairs.append((v, fid))
    return pairs


# --------------------------------------------------------------- execution
class Evaluator:
    def __init__(self, args: argparse.Namespace, eval_dir: Path, catalog: Dict[str, Dict[str, Any]]) -> None:
        self.args, self.eval_dir, self.catalog = args, eval_dir, catalog
        self.api = args.api_url.rstrip("/") + "/api/__research"
        self.exec_rel = f"llm-generated/_eval/{eval_dir.name}"
        (TESTS / self.exec_rel).mkdir(parents=True, exist_ok=True)

    def stage_spec(self, s: Dict[str, Any]) -> Tuple[str, Optional[str]]:
        """Copy the frozen spec into tests/ and return (relative path, integrity problem)."""
        src = s["run_dir"] / "specs" / s["frozen_spec"]
        code = src.read_text(encoding="utf-8")
        problem = None
        if s.get("expected_sha") and sha256(code) != s["expected_sha"]:
            problem = "frozen spec differs from the file validated in Stage 1"
        dst_dir = TESTS / self.exec_rel / s["run_id"]
        dst_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst_dir / s["frozen_spec"])
        return f"{self.exec_rel}/{s['run_id']}/{s['frozen_spec']}", problem

    def execute(self, s: Dict[str, Any], spec_rel: str, tag: str, reach: Optional[ReachReader],
                fault: Optional[str]) -> Dict[str, Any]:
        reset_app(self.api)
        if reach:
            reach.mark()
        pw = run_playwright(TESTS, spec_rel, self.args.base_url,
                            self.eval_dir / "pw-artifacts" / f"{s['run_id']}_{s['suite_id']}_{tag}")
        # frontend markers are fire-and-forget fetches; give them time to land
        time.sleep(self.args.reach_wait)
        recs = reach.new_records(fault) if (reach and fault) else []
        verdict = classify(pw)
        tests, _ = _collect(pw["report"]) if pw.get("report") else ([], [])
        return {"pw": pw, "verdict": verdict, "reach": recs, "roles": test_roles(tests)}

    def recheck_clean(self, suites: List[Dict[str, Any]]) -> Dict[str, str]:
        """Run each suite once on the clean app; returns suite key -> clean label."""
        out = {}
        for s in suites:
            spec_rel, problem = self.stage_spec(s)
            r = self.execute(s, spec_rel, "clean", None, None)
            key = f"{s['run_id']}/{s['suite_id']}"
            out[key] = r["verdict"]["label"]
            append_jsonl(self.eval_dir / "executions.jsonl", {
                "eval_id": self.eval_dir.name, "ts": now(), "purpose": "recheck_clean",
                "run_id": s["run_id"], "suite_id": s["suite_id"], "variant": s["variant"], "fault": None,
                "spec": spec_rel, "integrity_problem": problem, "duration_s": r["pw"]["duration_s"],
                **{k: r["verdict"][k] for k in ("label", "sublabel", "needs_review", "n_tests", "n_passed")},
                "error_excerpt": r["verdict"]["error_excerpt"][:1500]})
            print(f"  clean  {key}: {out[key]}")
        return out

    def evaluate_pair(self, variant: str, fault: str, suites: List[Dict[str, Any]], reach_path: Path,
                      clean: Optional[Dict[str, str]]) -> None:
        f = self.catalog[fault]
        reach = ReachReader(reach_path)
        S, P = VARIANT_FACTORS[variant]
        for s in suites:
            key = f"{s['run_id']}/{s['suite_id']}"
            base = {
                "eval_id": self.eval_dir.name, "run_id": s["run_id"], "suite_id": s["suite_id"],
                "scenario_id": s["scenario_id"], "goal_id": s["goal_id"], "variant": variant,
                "condition": s.get("condition"), "S": S, "P": P, "rep": s.get("rep"),
                "fault_id": fault, "fault_name": f.get("name"), "fault_factor": f.get("factor"),
                "fault_goal": f.get("goal"), "primary_analysis": bool(f.get("primary_analysis")),
                "stage1_label": s.get("final_label"), "n_repairs": s.get("n_repairs"),
                "expect_count": (s.get("history") or [{}])[-1].get("expect_count"),
                "total_tokens": (s.get("usage_total") or {}).get("total_tokens"),
                "dom_nodes": (s.get("snapshot_stats") or {}).get("domNodes"),
                "interactive_elements": (s.get("snapshot_stats") or {}).get("interactiveElements"),
            }
            if s.get("final_label") not in EXECUTABLE_STAGE1 or not s.get("frozen_spec"):
                append_jsonl(self.eval_dir / "outcomes.jsonl", {**base, "executed": False, "outcome": None})
                continue
            if clean is not None and clean.get(key) != "valid":
                # the app changed since Stage 1 or the suite became unstable: not judgeable
                append_jsonl(self.eval_dir / "outcomes.jsonl", {
                    **base, "executed": False, "outcome": "invalid_on_clean_recheck",
                    "clean_recheck": clean.get(key)})
                print(f"  {fault} {key}: skipped (clean re-check {clean.get(key)})")
                continue
            spec_rel, problem = self.stage_spec(s)
            attempts, last, results = [], None, []
            for k in range(1 + self.args.retries):
                r = self.execute(s, spec_rel, f"{fault}_a{k}", reach, fault)
                prov = run_outcome(r["verdict"], len(r["reach"]))
                attempts.append(prov)
                last = r
                results.append(r)
                append_jsonl(self.eval_dir / "executions.jsonl", {
                    "eval_id": self.eval_dir.name, "ts": now(), "purpose": "evaluate", "attempt": k,
                    "run_id": s["run_id"], "suite_id": s["suite_id"], "variant": variant, "fault": fault,
                    "spec": spec_rel, "integrity_problem": problem, "duration_s": r["pw"]["duration_s"],
                    **{x: r["verdict"][x] for x in ("label", "sublabel", "needs_review", "n_tests", "n_passed")},
                    "provisional": prov, "n_reach": len(r["reach"]),
                    "reach_where": sorted({x.get("where") for x in r["reach"]}),
                    "test_roles": r["roles"], "error_excerpt": r["verdict"]["error_excerpt"][:1500]})
                if prov != "retry":
                    break
            outcome = final_outcome(attempts, last["verdict"]["label"] if last else None)
            decisive = next((r for r, a in zip(results, attempts) if a != "retry"), last)
            roles = decisive["roles"] if decisive else []
            first = next((t for t in roles if t["role"] == "first_failure"), None)
            append_jsonl(self.eval_dir / "outcomes.jsonl", {
                **base, "executed": True, "outcome": outcome, "n_attempts": len(attempts),
                "fault_app_label": decisive["verdict"]["label"] if decisive else None,
                "fault_app_sublabel": decisive["verdict"]["sublabel"] if decisive else None,
                "n_reach": len(decisive["reach"]) if decisive else 0,
                "reach_where": sorted({x.get("where") for x in decisive["reach"]}) if decisive else [],
                "n_tests": decisive["verdict"]["n_tests"] if decisive else None,
                "first_failure_test": first["title"] if first else None,
                "first_failure_kind": first["failure_kind"] if first else None,
                "n_cascade": sum(t["role"] == "cascade" for t in roles),
                # detected via a value mismatch is clear evidence; via locator/timeout it may be timing
                "needs_review": outcome == "needs_manual_review" or (
                    outcome == "detected" and (first or {}).get("failure_kind") != "assertion"),
                "integrity_problem": problem,
                "flaky_suite": s.get("final_label") == "flaky",
            })
            print(f"  {fault} {key}: {outcome}  (attempts {attempts}, reach {len(decisive['reach']) if decisive else 0})")


# --------------------------------------------------------------------- main
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", nargs="+", required=True, help="Stage 1 run ids under research/llm-results/runs/")
    ap.add_argument("--manage-servers", action="store_true", help="start/stop the app for each (variant, fault)")
    ap.add_argument("--plan", action="store_true", help="print the (variant, fault) pairs and exit")
    ap.add_argument("--faults", nargs="*", help="limit to these fault ids (default: all implemented)")
    ap.add_argument("--variants", nargs="*", help="limit to these variants")
    ap.add_argument("--include-unimplemented", action="store_true",
                    help="also run faults whose catalog status is not 'implemented'")
    ap.add_argument("--retries", type=int, default=2,
                    help="re-runs when a run fails without reach or hits an environment error (§6.2)")
    ap.add_argument("--reach-wait", type=float, default=1.5, help="seconds to wait for frontend reach markers")
    ap.add_argument("--no-recheck-clean", action="store_true",
                    help="managed mode: skip the clean-app re-check before fault runs")
    ap.add_argument("--kill-existing", action="store_true",
                    help="managed mode: kill whatever listens on the app ports first (your own dev servers!)")
    ap.add_argument("--reach-log", default=None, help="attached mode: reach log path if /info does not report it")
    ap.add_argument("--base-url", default="http://localhost:5173")
    ap.add_argument("--api-url", default="http://localhost:3000")
    ap.add_argument("--eval-id", default=None)
    ap.add_argument("--note", default="")
    args = ap.parse_args()

    catalog = load_catalog()
    suites, run_metas = load_suites(args.runs)
    pairs = plan_pairs(suites, catalog, args.faults, args.variants, args.include_unimplemented)

    print("Stage 1 suites:")
    for v in sorted({s["variant"] for s in suites}):
        vs = [s for s in suites if s["variant"] == v]
        ok = sum(s["final_label"] in EXECUTABLE_STAGE1 for s in vs)
        print(f"  variant {v}: {len(vs)} suites, {ok} executable (valid/flaky)")
    print("(variant, fault) pairs: " + (", ".join(f"{v}+{f}" for v, f in pairs) or "none"))
    skipped = sorted({fid for fid, f in catalog.items() if f.get("status") != "implemented"})
    if skipped and not args.include_unimplemented:
        print(f"  not implemented yet (skipped): {', '.join(skipped)}")
    if args.plan:
        return
    if not pairs and args.manage_servers:
        raise SystemExit("nothing to evaluate")

    eval_id = args.eval_id or dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-eval"
    eval_dir = EVAL_RUNS / eval_id
    eval_dir.mkdir(parents=True, exist_ok=True)
    app_commit = cmd_out(["git", "rev-parse", "HEAD"], ROOT)
    meta: Dict[str, Any] = {
        "eval_id": eval_id, "started_at": now(), "evaluate_version": EVAL_VERSION, "note": args.note,
        "mode": "managed" if args.manage_servers else "attached",
        "params": {k: getattr(args, k) for k in ("retries", "reach_wait", "no_recheck_clean", "base_url")},
        "stage1_runs": {rid: {"model": m.get("model"), "model_versions_seen": m.get("model_versions_seen"),
                              "app_commit": (m.get("app") or {}).get("git_commit")}
                        for rid, m in run_metas.items()},
        "app": {"git_commit": app_commit,
                "git_dirty": bool(cmd_out(["git", "status", "--porcelain", "--", "frontend", "backend"], ROOT))},
        "versions": {"python": platform.python_version(), "node": cmd_out(["node", "-v"]),
                     "playwright": cmd_out([NPX, "playwright", "--version"], TESTS), "os": platform.platform()},
        "pairs": [],
    }
    # app code drift since Stage 1 (judgement assumes the same clean app)
    for rid, m in meta["stage1_runs"].items():
        c = m.get("app_commit")
        if c and c != app_commit:
            changed = cmd_out(["git", "diff", "--name-only", c, "--", "frontend/src", "backend/src"], ROOT)
            m["app_files_changed_since"] = changed.splitlines() if changed else []
            if changed:
                print(f"  NOTE: app code changed since Stage 1 run {rid} ({len(m['app_files_changed_since'])} files)."
                      + ("" if args.manage_servers and not args.no_recheck_clean
                         else " Consider --manage-servers to re-check suites on the clean app."))
    meta_path = eval_dir / "eval.json"
    write_meta(meta_path, meta)
    ev = Evaluator(args, eval_dir, catalog)
    print(f"eval {eval_id} -> {eval_dir}")

    try:
        if args.manage_servers:
            from urllib.parse import urlparse
            ports = [urlparse(u).port for u in (args.api_url, args.base_url)]
            busy = [p for p in ports if p and port_in_use(p)]
            if busy:
                if not args.kill_existing:
                    raise SystemExit(f"ports {busy} are in use - stop your dev servers first "
                                     "(or pass --kill-existing)")
                for p in busy:
                    for pid in listening_pids(p):
                        kill_tree(pid)
                print(f"  killed existing servers on ports {busy}")
            root_dir = ROOT
            for variant in sorted({v for v, _ in pairs}):
                vsuites = [s for s in suites if s["variant"] == variant]
                clean = None
                if not args.no_recheck_clean:
                    print(f"[{variant} + none] clean re-check")
                    with AppServers(root_dir, variant, None, None, eval_dir, args.api_url, args.base_url) as srv:
                        info = srv.start()
                        meta["pairs"].append({"variant": variant, "fault": None, "switches": info, "ts": now()})
                        clean = ev.recheck_clean([s for s in vsuites if s["final_label"] in EXECUTABLE_STAGE1
                                                  and s.get("frozen_spec")])
                for v2, fault in pairs:
                    if v2 != variant:
                        continue
                    print(f"[{variant} + {fault}]")
                    reach_path = eval_dir / f"reach-{variant}-{fault}.jsonl"
                    with AppServers(root_dir, variant, fault, reach_path, eval_dir, args.api_url,
                                    args.base_url) as srv:
                        info = srv.start()
                        if (info["backend"].get("fault") != fault
                                or info["frontend"].get("VITE_STUDYFLOW_FAULT") not in (fault, None)):
                            raise SystemExit(f"servers report unexpected switches: {info}")
                        meta["pairs"].append({"variant": variant, "fault": fault, "switches": info, "ts": now()})
                        write_meta(meta_path, meta)
                        ev.evaluate_pair(variant, fault, vsuites, reach_path, clean)
        else:
            info = http_json(args.api_url.rstrip("/") + "/api/__research/info")
            if not info:
                raise SystemExit("research API not reachable - start the backend with STUDYFLOW_RESEARCH_API=1, "
                                 "or use --manage-servers")
            variant, fault = info.get("variant"), info.get("fault")
            if not fault:
                raise SystemExit("the running app has no fault switched on - Stage 2 needs STUDYFLOW_FAULT=Fk "
                                 "(backend AND frontend)")
            if fault not in catalog or variant not in (catalog[fault].get("applicable_variants") or []):
                raise SystemExit(f"fault {fault} is not applicable to variant {variant} (catalog.yaml)")
            fe = frontend_switches(args.base_url)
            if fe.get("VITE_STUDYFLOW_FAULT") is None:
                print("  WARNING: could not read the frontend switches; make sure VITE_STUDYFLOW_* match")
            elif fe["VITE_STUDYFLOW_FAULT"].upper() != fault or (fe.get("VITE_STUDYFLOW_VARIANT") or "").upper() != variant:
                raise SystemExit(f"frontend runs {fe}, backend runs variant={variant} fault={fault} - "
                                 "restart both with the same switches")
            reach_raw = info.get("reachLog") or args.reach_log
            if not info.get("reachLogEnabled") or not reach_raw:
                raise SystemExit("backend has no STUDYFLOW_REACH_LOG - without reach records missed and "
                                 "no_opportunity cannot be told apart")
            vsuites = [s for s in suites if s["variant"] == variant]
            if not vsuites:
                raise SystemExit(f"no Stage 1 suites for variant {variant} in {args.runs}")
            meta["pairs"].append({"variant": variant, "fault": fault, "switches": {"backend": info, "frontend": fe},
                                  "ts": now()})
            write_meta(meta_path, meta)
            print(f"[{variant} + {fault}] (attached)")
            ev.evaluate_pair(variant, fault, vsuites, Path(reach_raw), None)
    finally:
        meta["finished_at"] = now()
        write_meta(meta_path, meta)
    print(f"done. outcomes: {eval_dir / 'outcomes.jsonl'}")
    print("next: python harness/collect_outcomes.py")


if __name__ == "__main__":
    main()
