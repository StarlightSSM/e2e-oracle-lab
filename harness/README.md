# harness: LLM 테스트 생성·평가 실험 하네스

실험 절차와 판정 규칙은 [`docs/research/PROTOCOL.md`](../docs/research/PROTOCOL.md)를 따릅니다. 이 폴더는 그 프로토콜을 실행하는 코드입니다.

| 파일 | 역할 |
|---|---|
| `generate.py` | **Stage 1.** 스위트를 생성하고 정상 앱에서 검증합니다. 수정 루프는 정상 앱에서 난 실패만 받습니다. 이어서 flaky 재실행을 하고 최종 파일을 고정합니다. |
| `evaluate.py` | **Stage 2.** 고정된 스위트를 결함 앱(F1–F7)에서 실행해 detected, missed, no_opportunity를 판정합니다. LLM을 부르지 않아 비용이 없습니다. |
| `stage2_rules.py` | Stage 2 판정 규칙(PROTOCOL §6.2–6.3). 입출력이 없는 순수 함수라 `selftest_eval.py`로 점검합니다. |
| `servers.py` | `--manage-servers`용. 변형×결함마다 백엔드·프론트엔드를 띄우고 끕니다. |
| `collect_outcomes.py` | Stage 2 결과 → `research/analysis/` 분석 표(outcomes, 결함별 탐지, 실패 유형) |
| `review.py` | 사람 재판정 시트 생성(`sample`)과 Cohen's κ 계산(`kappa`). 합의된 판정은 `manual_labels.csv`로 반영 |
| `analyze.py` | PROTOCOL §8 주모형과 민감도 분석(Python). 논문 최종 수치는 `research/analysis/glmm.R`(lme4) |
| `selftest_eval.py` | Stage 2 판정 규칙 점검. 앱·LLM 없이 실행 |
| `llm.py` | 모델 호출 계층. 모델을 바꾸면 이 파일과 `--provider`, `--model` 옵션만 바뀝니다. |
| `playwright_runner.py` | Playwright 실행과 생성 단계 라벨 판정 |
| `selftest_labels.py` | 정답 라벨을 아는 테스트로 판정기를 점검합니다. LLM을 호출하지 않아 비용이 들지 않습니다. 판정 규칙을 바꿀 때마다 실행하세요. |
| `check_connection.py` | Gemini API 연결 확인 |
| `prompts/` | 고정 프롬프트 템플릿. 내용을 바꾸면 파일명의 버전(`_v2`)을 올리세요. 해시가 `run.json`에 기록됩니다. |

## 준비 (최초 1회)
```powershell
pip install -r harness/requirements.txt
cd tests; npm install; npx playwright install chromium; cd ..
```
- API 키는 `StudyFlow/.env`에 `GEMINI_API_KEY=...`로 넣습니다. 이 파일은 git에 올라가지 않습니다.
- 지금 쓰는 Python 3.9는 지원이 끝난 버전입니다. 본 실험 전에 Python 3.12 이상과 venv 환경으로 옮기는 걸 권장합니다.

## 실행
전체 순서는 [`docs/RUNNING.md`](../docs/RUNNING.md)를 따르세요. 요약하면 다음과 같습니다.
```powershell
# 1) 앱 실행: 시나리오와 같은 변형, 결함 none (터미널 2개, 각 폴더 안에서)
#    backend : $env:STUDYFLOW_RESEARCH_API="1"; $env:STUDYFLOW_VARIANT="B"; $env:STUDYFLOW_FAULT="none"; npm run dev
#    frontend: $env:VITE_STUDYFLOW_VARIANT="B"; $env:VITE_STUDYFLOW_FAULT="none"; npm run dev

# 2) 판정기 자체 점검 (무료)
python harness/selftest_labels.py

# 3) 생성 + 정상 앱 검증 (StudyFlow 루트에서)
python harness/generate.py --scenario research/scenarios/G2-B.json --reps 3
```

**자동 사전 점검**
- 연구용 API가 꺼져 있으면 중단합니다.
- 결함이 켜진 앱이면 중단합니다.
- 시나리오의 변형과 앱의 변형이 다르면 중단합니다.
- 통과하면, snapshot 캡처 전과 Playwright 실행 전마다 DB를 seed 상태로 초기화합니다.

연구용 API가 없는 앱에서만 `--no-reset`을 쓰세요. `SMOKE-*` 시나리오는 Vite 기본 화면(commit `d6eb633`)이 대상이라 현재 앱에서는 쓰지 않습니다.

## 결과 위치: `research/llm-results/runs/<run_id>/`
| 파일 | 내용 |
|---|---|
| `run.json` | 모델, 실제로 응답한 모델 버전, 프롬프트 해시, 앱 git commit, 도구 버전 |
| `calls.jsonl` | LLM 호출 1회당 1줄: 응답 원문, 토큰(생각 토큰 포함), 지연 시간, 실패한 시도 |
| `executions.jsonl` | Playwright 실행 1회당 1줄: 라벨, 오류 발췌, `expect` 개수 |
| `suites.jsonl` | 스위트 1개당 1줄: 최종 라벨, 수정 이력, flaky 재실행 결과, 비용 합계, DOM 공변량 |
| `specs/`, `snapshots/` | 생성된 모든 코드(단계별), LLM에 보여준 ARIA snapshot |
| `pw-artifacts/` | 실패 시 trace, 스크린샷, 녹화. git에서 제외합니다. |

## Stage 2 이후: 결함 앱 평가 → 집계 → 사람 검증 → 분석
```powershell
python harness/selftest_eval.py                                   # 판정 규칙 점검 (무료, 앱 불필요)
python harness/evaluate.py --runs <run_id> [<run_id> ...] --plan  # 돌릴 (변형, 결함) 조합 확인

# A) 자동: 포트 3000/5173이 비어 있어야 함. 조합마다 서버를 띄우고 끕니다.
python harness/evaluate.py --runs <run_id> ... --manage-servers
# B) 수동: 앱을 변형+결함+도달 기록으로 직접 띄운 뒤 (docs/RUNNING.md §4)
python harness/evaluate.py --runs <run_id> ...

python harness/collect_outcomes.py      # -> research/analysis/*.csv, summary.md
python harness/review.py sample         # 사람 2인 재판정 시트 (needs_review 전부 + 나머지 20%)
python harness/review.py kappa          # κ 계산, 합의 판정 -> manual_labels.csv
python harness/collect_outcomes.py      # 사람 판정 반영해 다시 집계
pip install -r harness/requirements-analysis.txt
python harness/analyze.py --sensitivity # 주모형 + 민감도 3개 -> model_report.md
```

**Stage 2 판정 방식 (PROTOCOL §6.2)**
- 결함 앱 실행 전마다 DB를 초기화하고, 실행 동안 새로 쌓인 도달 기록만 셉니다. 프론트엔드 도달 기록은 비동기로 오므로 실행 뒤 1.5초 기다립니다(`--reach-wait`).
- 실패했는데 도달 기록이 없거나 환경 오류가 나면 최대 2회 다시 실행합니다(`--retries`). 계속 실패하면 `needs_manual_review`가 됩니다.
- 자동 모드는 결함 앱에 앞서 **정상 앱에서 각 스위트를 한 번 다시 돌립니다.** Stage 1 이후 앱 코드가 바뀌었을 수 있기 때문입니다. 여기서 실패한 스위트는 `invalid_on_clean_recheck`로 분석에서 제외됩니다.
- 고정 스위트 파일의 해시를 Stage 1 검증 때 해시와 비교해, 다르면 `integrity_problem`에 기록합니다.
- 테스트 단위로는 첫 실패만 결함 탓으로 보고(`first_failure_kind`: assertion/locator/timeout), 뒤의 실패는 `n_cascade`로 셉니다. 첫 실패가 값 비교(assertion)가 아닌 `detected`는 사람 검토 대상(`needs_review`)입니다.
- 사전 점검: 실행 중인 앱의 결함·변형을 백엔드 `/api/__research/info`와 **프론트엔드 Vite 환경값**에서 모두 읽어, 둘이 다르면 중단합니다.

결과: `research/evaluation/runs/<eval_id>/` (`eval.json`, `executions.jsonl`, `outcomes.jsonl`). `verify-*` 실행은 집계에서 기본 제외합니다.

## Stage 2 검증 기록 (2026-12-03)
- `verify-stage2-B-F1`: 11-12 수동 미리보기와 같은 스위트(`pilot-g2-B-001`)를 자동 모드로 실행했습니다. 정상 앱 재확인 2/2 통과, B+F1에서 **2/2 detected**, 도달 기록 2건·4건으로 수동 결과와 일치했습니다.
- 두 스위트 모두 첫 실패가 `locator`로 분류되어 `needs_review`가 붙었습니다. LLM이 기대값 검사를 `getByText('완료 5 / 전체 12')`가 "보여야 한다"는 형태로 썼기 때문입니다. 값 비교인지 locator 문제인지 기계가 가릴 수 없는 사례라 사람 검토로 넘기는 것이 의도된 동작입니다.
- `selftest_eval.py` 23/23 통과. `analyze.py`는 효과를 아는 합성 데이터(960행)로 점검했습니다. 변분 베이즈 구간은 좁게 나오는 경향이 있어, 최종 수치는 `glmm.R`로 냅니다.

## 스모크 검증 기록 (2026-11-12, Vite 기본 화면 대상)
- `pilot-smoke-001`: `gemini-3.5-flash`를 요청했는데 **`gemini-3.6-flash`가 응답**했습니다. 2회 반복 모두 step 0에서 `valid`였고, flaky 재실행 3회도 모두 통과했습니다.
- `pilot-smoke-002`: 명세를 일부러 틀리게 준 시나리오입니다. step 0에서 `oracle_error`가 났고, 정상 앱 실패만 받아 1회 수정한 뒤 `valid`가 됐습니다. `expect` 개수는 2개 그대로 유지됐습니다.
- `selftest_labels.py`: 4개 사례(valid, oracle_error, locator 실패, 문법 오류)가 모두 통과했습니다.
