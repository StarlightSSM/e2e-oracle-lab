"""Main model and sensitivity analyses (PROTOCOL.md §8) on research/analysis/outcomes.csv.

  python harness/analyze.py                     # main: primary faults (F2, F5, F6, F7)
  python harness/analyze.py --sensitivity       # + covariates, without flaky, all faults
  python harness/analyze.py --input other.csv --out some/dir

Model:  detected ~ S * P + (1|goal) + (1|suite) + (1|fault_type)

Two estimates are reported side by side:
  1. Bayesian mixed logistic model with the three random intercepts
     (statsmodels BinomialBayesMixedGLM, variational Bayes): OR with 95% credible interval
  2. fixed-effects logistic regression with suite-clustered standard errors: OR with 95% CI
     (a frequentist check that does not depend on the variational approximation)
For the final thesis numbers, research/analysis/glmm.R fits the same model with lme4::glmer.
Needs: pip install -r harness/requirements-analysis.txt
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_IN = ROOT / "research" / "analysis" / "outcomes.csv"
DEFAULT_OUT = ROOT / "research" / "analysis"
TERMS = ["S", "P", "S:P"]


def prepare(df: pd.DataFrame, outcome: str, primary_only: bool, covariates: bool) -> pd.DataFrame:
    d = df.copy()
    if primary_only:
        d = d[d["primary_analysis"].astype(str) == "True"]
    d = d[pd.to_numeric(d[outcome], errors="coerce").notna()].copy()
    d["y"] = pd.to_numeric(d[outcome]).astype(int)
    d["S"] = pd.to_numeric(d["S"]).astype(int)
    d["P"] = pd.to_numeric(d["P"]).astype(int)
    d["suite"] = d["run_id"].astype(str) + "/" + d["suite_id"].astype(str)
    d["goal"] = d["goal_id"].astype(str)
    d["fault_type"] = d["fault_id"].astype(str)
    if covariates:
        for c in ("dom_nodes", "interactive_elements"):
            v = pd.to_numeric(d[c], errors="coerce")
            d[c + "_z"] = (v - v.mean()) / (v.std() or 1.0)
        d = d.dropna(subset=["dom_nodes_z", "interactive_elements_z"])
    return d


def cell_table(d: pd.DataFrame) -> List[Dict[str, Any]]:
    out = []
    for (s, p), g in d.groupby(["S", "P"]):
        out.append({"S": int(s), "P": int(p), "n": int(len(g)), "detected": int(g["y"].sum()),
                    "rate": round(float(g["y"].mean()), 4)})
    return out


def or_row(term: str, est: float, lo: float, hi: float) -> Dict[str, Any]:
    return {"term": term, "log_or": round(est, 4), "OR": round(math.exp(est), 3),
            "lo95": round(math.exp(lo), 3), "hi95": round(math.exp(hi), 3)}


def fit_bayes_mixed(d: pd.DataFrame, rhs: str) -> Dict[str, Any]:
    from statsmodels.genmod.bayes_mixed_glm import BinomialBayesMixedGLM
    vc = {}
    for name in ("goal", "suite", "fault_type"):
        if d[name].nunique() > 1:
            vc[name] = f"0 + C({name})"
    if not vc:
        return {"error": "no grouping factor has more than one level"}
    m = BinomialBayesMixedGLM.from_formula(f"y ~ {rhs}", vc, d)
    r = m.fit_vb()
    names = list(m.exog_names)
    rows = []
    for i, n in enumerate(names):
        if n == "Intercept":
            continue
        mu, sd = float(r.fe_mean[i]), float(r.fe_sd[i])
        rows.append(or_row(n, mu, mu - 1.96 * sd, mu + 1.96 * sd))
    vcs = {vn: round(float(np.exp(r.vcp_mean[j])), 4) for j, vn in enumerate(m.vcp_names)}
    return {"method": "BinomialBayesMixedGLM (VB), random intercepts: " + ", ".join(vc),
            "fixed": rows, "random_sd_posterior_mean": vcs}


def fit_cluster_logit(d: pd.DataFrame, rhs: str) -> Dict[str, Any]:
    import statsmodels.formula.api as smf
    if d["y"].nunique() < 2:
        return {"error": "outcome has a single value"}
    try:
        r = smf.logit(f"y ~ {rhs}", d).fit(disp=0, cov_type="cluster",
                                          cov_kwds={"groups": pd.factorize(d["suite"])[0]})
    except Exception as e:  # noqa: BLE001 - perfect separation etc. on tiny pilots
        return {"error": f"{type(e).__name__}: {e}"}
    ci = r.conf_int()
    rows = [or_row(n, float(r.params[n]), float(ci.loc[n, 0]), float(ci.loc[n, 1]))
            for n in r.params.index if n != "Intercept"]
    return {"method": "logit, suite-clustered SE", "fixed": rows, "n": int(r.nobs)}


def run_model(label: str, d: pd.DataFrame, covariates: bool) -> Dict[str, Any]:
    rhs = "S * P" + (" + dom_nodes_z + interactive_elements_z" if covariates else "")
    res: Dict[str, Any] = {"model": label, "n_rows": int(len(d)), "n_suites": int(d["suite"].nunique()),
                           "n_goals": int(d["goal"].nunique()), "faults": sorted(d["fault_type"].unique()),
                           "cells": cell_table(d)}
    if len(d) == 0:
        res["error"] = "no rows (no primary-analysis fault has been evaluated yet)"
        return res
    missing = [f for f in ("S", "P") if d[f].nunique() < 2]
    if missing or len(d) < 8:
        res["error"] = (f"not estimable yet: factor(s) {missing} have a single level" if missing
                        else f"only {len(d)} rows")
        return res
    res["bayes_mixed"] = fit_bayes_mixed(d, rhs)
    res["cluster_logit"] = fit_cluster_logit(d, rhs)
    return res


def to_markdown(results: List[Dict[str, Any]]) -> str:
    L = ["# 분석 결과 (자동 생성, PROTOCOL §8)", "",
         "`detected ~ S * P + (1|goal) + (1|suite) + (1|fault_type)`, OR과 95% 구간. "
         "논문 최종 수치는 `research/analysis/glmm.R`(lme4)로 확인한다.", ""]
    for r in results:
        L += [f"## {r['model']}", "",
              f"- 행 {r['n_rows']}개, 스위트 {r['n_suites']}개, 목표 {r['n_goals']}개, 결함 {', '.join(r['faults'])}", "",
              "| S | P | n | detected | 탐지율 |", "|---|---|---|---|---|"]
        L += [f"| {c['S']} | {c['P']} | {c['n']} | {c['detected']} | {c['rate']:.2f} |" for c in r["cells"]]
        if r.get("error"):
            L += ["", f"> 추정 불가: {r['error']}", ""]
            continue
        for key in ("bayes_mixed", "cluster_logit"):
            m = r[key]
            L += ["", f"**{m.get('method', key)}**", ""]
            if m.get("error"):
                L += [f"> {m['error']}"]
                continue
            L += ["| 항 | OR | 95% 구간 |", "|---|---|---|"]
            L += [f"| {x['term']} | {x['OR']} | [{x['lo95']}, {x['hi95']}] |" for x in m["fixed"]]
            if m.get("random_sd_posterior_mean"):
                L += ["", "무선효과 SD(사후 평균): " + ", ".join(f"{k} {v}" for k, v in
                                                       m["random_sd_posterior_mean"].items())]
        L.append("")
    return "\n".join(L) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", default=str(DEFAULT_IN))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--sensitivity", action="store_true", help="also fit the three §8 sensitivity models")
    args = ap.parse_args()

    df = pd.read_csv(args.input, encoding="utf-8-sig")
    results = [run_model("주모형: 공통 결함", prepare(df, "detected", True, False), False)]
    if args.sensitivity:
        results += [
            run_model("민감도 1: DOM 공변량 추가", prepare(df, "detected", True, True), True),
            run_model("민감도 2: flaky 스위트 제외", prepare(df, "detected_sens", True, False), False),
            run_model("민감도 3: 요인 특이 결함 포함", prepare(df, "detected", False, False), False),
        ]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "model_results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    md = to_markdown(results)
    (out / "model_report.md").write_text(md, encoding="utf-8")
    print(md)


if __name__ == "__main__":
    main()
