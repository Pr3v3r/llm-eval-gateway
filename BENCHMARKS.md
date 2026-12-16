# Benchmarks (reproducible run)

**Date:** 2026-11-16  
**Environment:** macOS (darwin), Python 3.12.7, project venv deps from `requirements.txt` (`fastapi==0.115.6`, `uvicorn==0.34.0`, `httpx==0.28.1`, etc.)  
**Command context:** run from `llm-eval-gateway/` with `.venv` activated. `GEMINI_API_KEY` loaded from local `.env` (key value not recorded).

## 1) Test suite
| Metric | Result |
|---|---:|
| Command | `python -m pytest -q` |
| Passed | 15 |
| Failed | 0 |
| Errors | 0 |
| Pass rate | 100% (15/15) |

## 2) Eval suite (live Gemini API, passing)
**Models (updated to active/working for this key):** `PRIMARY_MODEL=gemini-3-flash-preview`, `FALLBACK_MODEL=gemini-flash-lite-latest` (set in `.env` and `.env.example`).

### 2a) `python evals/run_eval.py` (live)
Command (with `.env` loaded, `LLM_MOCK=0`):
```bash
python evals/run_eval.py
```

| Metric | Value |
|---|---:|
| Total cases | 20 |
| JSON validity | 100.0% (20/20) |
| Category accuracy | 100.0% (20/20) |
| p95 latency | 3708.07 ms |
| Latency SLA | 8000.0 ms |
| Result | **PASS** |

### 2b) Instrumented live metrics pass (same dataset/app path, for p50/cost)
| Metric | Value |
|---|---:|
| Total cases | 20 |
| JSON validity | 100.0% (20/20) |
| Category accuracy | 100.0% (20/20) |
| p50 latency | 2738.92 ms |
| p95 latency | 3430.04 ms |
| Total estimated cost (gateway estimate) | $0.00067580 USD |
| Est. cost per 1k requests (linear extrapolation) | $0.03379 USD |
| Models observed in responses | `gemini-3-flash-preview`, `gemini-flash-lite-latest` |

*Note: latency/cost vary by run and network/API conditions; results above are from a real live run on 2026-11-16.*

## 3) Eval suite (mock mode comparison, deterministic)
Command:
```bash
LLM_MOCK=1 (in-process FastAPI TestClient over evals/dataset.jsonl, temp SQLite DB)
```

| Metric | Value |
|---|---:|
| Total cases | 20 |
| JSON validity | 100.0% (20/20) |
| Category accuracy | 85.0% (17/20) |
| p50 latency | 13.08 ms |
| p95 latency | 25.34 ms |
| Total estimated cost (app estimate) | $0.00011187 USD *(pre-fix: mock made no API call but was billed at the default rate)* |
| Total estimated cost (app estimate, corrected 2026-12-15) | **$0.00000000 USD** (mock mode makes no API call) |
| Result | PASS (validity ≥100%, accuracy ≥85%, p95 ≤ 8000 ms SLA) |

## 4) Guardrail & PII/secrets stress test (local app, mock mode)
Method: 5 `POST /v1/generate` requests against local uvicorn instance (`LLM_MOCK=1`) containing synthetic PII/secrets (email, Google API key `AIza...`, OpenAI key `sk-...`, Indian phone, SSN, GitHub `ghp_...`). Verified detection/redaction counts in response and confirmed raw markers absent from stored `redacted_prompt` in `/api/stats`.

| Metric | Value |
|---|---:|
| Requests | 5 |
| Redaction detection rate | 100.0% (5/5) |
| Redacted before model egress/storage | 100.0% (5/5, no raw markers in stored prompts) |
| Gateway processing overhead (avg, end-to-end request in mock mode) | 30.53 ms |
| Gateway processing overhead (p50) | 25.56 ms |
| Gateway processing overhead (p95/max observed) | 50.76 ms |

## 5) Resilience/fallback stress test
Method: 10 in-process requests with `MOCK_FAIL_PRIMARY=1`, `LLM_MOCK=1` (`PRIMARY_MODEL=primary-mock`, `FALLBACK_MODEL=fallback-mock`).

| Metric | Value |
|---|---:|
| Requests | 10 |
| Automatic fallback recovery (`primary-mock` -> `fallback-mock`) | 100.0% (10/10) |
| Fallback flag true | 10/10 |

## 6) Model availability check (for provided key)
`GET https://generativelanguage.googleapis.com/v1beta/models` returned 200 and listed models with `generateContent` support. Probed `generateContent` calls identified working models for this key including: `gemini-3-flash-preview`, `gemini-flash-lite-latest`, `gemini-3.1-flash-lite-preview`. Several other listed models returned 404 (no longer available to new users), 429 (quota), 503 (high demand), or timeouts during probing. Selected active pair: **primary `gemini-3-flash-preview`, fallback `gemini-flash-lite-latest`**.

## 7) Reproduction commands
```bash
cd llm-eval-gateway
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# tests
python -m pytest -q

# mock eval (reproducible, deterministic)
LLM_MOCK=1 python evals/run_eval.py

# live eval (loads .env; requires valid key/model access)
# ensure PRIMARY_MODEL/FALLBACK_MODEL are valid for your key
python3 - <<'PY'
import os, subprocess, sys
for line in open('.env'):
    line=line.strip()
    if not line or line.startswith('#') or '=' not in line: continue
    k,v=line.split('=',1); os.environ[k.strip()]=v.strip().strip('"').strip("'")
os.environ['LLM_MOCK']='0'
raise SystemExit(subprocess.run([sys.executable,'evals/run_eval.py'], env=os.environ.copy()).returncode)
PY
```
Raw intermediate JSON artifacts from stress/instrumented runs may be generated under `/tmp` (not committed). `evals/results/` holds one timestamped JSON file per eval run (gitignored); the legacy `evals/results.json` is no longer written.