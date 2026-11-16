# Benchmarks (reproducible run)

**Date:** 2026-11-16  
**Environment:** macOS (darwin), Python 3.12.7, project venv deps from `requirements.txt` (`fastapi==0.115.6`, `uvicorn==0.34.0`, `httpx==0.28.1`, etc.)  
**Command context:** run from `llm-eval-gateway/` with `.venv` activated. Key loaded from local `.env` for live attempts (key value not recorded).

## 1) Test suite
| Metric | Result |
|---|---:|
| Command | `python -m pytest -q` |
| Passed | 15 |
| Failed | 0 |
| Errors | 0 |
| Pass rate | 100% (15/15) |

## 2) Eval suite (mock mode, deterministic)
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
| Total estimated cost (app estimate) | $0.00011187 USD |
| Result | PASS (validity ≥100%, accuracy ≥85%, p95 ≤ 8000 ms SLA) |

## 3) Eval suite (live Gemini API attempt)
`GEMINI_API_KEY` was present in `.env`. Live `generateContent` calls were attempted via the app (no mock), loading `.env` and setting `LLM_MOCK=0`.

| Metric | Value |
|---|---:|
| Total cases | 20 |
| JSON validity | 0.0% (0/20) — requests did not complete successfully |
| Category accuracy | 0.0% (0/20) |
| p50 latency (request wall time, incl. failures) | 417.18 ms |
| p95 latency (request wall time, incl. failures) | 1058.94 ms |
| Total USD cost recorded by gateway | $0.00000000 (no successful tokened responses) |
| HTTP/gateway outcome | 502 (generation failed) for probed/all cases |

**Observed API behavior (reproducible probes):**
- `POST .../v1beta/models/gemini-2.5-flash:generateContent` → `404 NOT_FOUND`: *"This model models/gemini-2.5-flash is no longer available to new users..."* (API suggested updating model/API usage).
- Additional model probes (e.g. `gemini-flash-latest`, `gemini-flash-lite-latest`) encountered `httpx.ReadTimeout` during probing in this environment.
- Conclusion: with the provided key in this environment, live quality/cost metrics from successful Gemini responses could not be collected; mock-mode metrics above are fully reproducible and CI-safe.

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

## 6) Reproduction commands
```bash
cd llm-eval-gateway
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# tests
python -m pytest -q

# mock eval (reproducible)
LLM_MOCK=1 python evals/run_eval.py

# live attempt (requires valid key/model access in .env)
# set -a; source .env; set +a; export LLM_MOCK=0
# python evals/run_eval.py
```
Raw intermediate JSON artifacts generated during this run: `/tmp/mock_eval.json`, `/tmp/live_eval.json`, `/tmp/pii_stress.json`, `/tmp/fallback_stress.json` (not committed).
