# llm-eval-gateway

A small LLM gateway for IT-operations incident triage: it guards, routes, logs, and monitors calls to the Gemini API, and has a CI eval gate that fails the build on quality regression. Designed to be easy to clone, run with one `uvicorn` command, and demo.

## What it is
- **Guardrails:** redacts emails, API keys (`AIza...`, `sk-...`, `ghp_...`, `AKIA...`), SSN-style IDs, Aadhaar-style 12-digit IDs, and Indian phone numbers before model calls/storage.
- **Prompted triage:** two prompt versions (`v1`, `v2`) that return structured JSON (`category`, `severity`, `summary`, `next_step`).
- **Resilient routing:** primary model with 2 attempts + exponential backoff, then failover once to fallback on timeouts/429/5xx.
- **Telemetry:** SQLite persistence, Prometheus metrics, OpenTelemetry spans (console exporter optional).
- **Dashboard:** self-contained HTML page with auto-refresh stats.
- **Evals + CI:** dataset-driven eval and GitHub Actions gate.

## Architecture

```text
                        +----------------------+
                        |      Client / CI     |
                        +----------+-----------+
                                   |
                                   v
                         POST /v1/generate
                                   |
                                   v
                        +----------+-----------+
                        |      Guardrails      |
                        | redact + count types |
                        +----------+-----------+
                                   | (redacted only)
                                   v
                        +----------+-----------+
                        |  Resilient Router    |
                        | primary x2 -> fallback|
                        +----+------------+----+
                             |            |
                       Gemini REST     Mock (LLM_MOCK=1 or no key)
                             |            |
                             +-----+------+
                                   v
                        +----------+-----------+
                        |  Parse/Cost/Response |
                        +----+-----------+-----+
                             |           |
                             v           v
                    SQLite (telemetry)  Prometheus /metrics
                             |
                             v
                    /api/stats -> /dashboard
```

## Run instructions

```bash
cd llm-eval-gateway
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env  # optional: edit as needed
uvicorn app.main:app --reload
```

App runs at `http://127.0.0.1:8000`.

## Environment variables
| Variable | Description | Default |
|---|---|---|
| `GEMINI_API_KEY` | Gemini API key. If missing (or `LLM_MOCK=1`), mock mode is used. | empty |
| `PRIMARY_MODEL` | Primary Gemini model name. | `gemini-1.5-flash` |
| `FALLBACK_MODEL` | Fallback Gemini model name. | `gemini-1.5-flash-8b` |
| `LLM_MOCK` | `1` to force deterministic mock classifier. | `0` |
| `MOCK_FAIL_PRIMARY` | `1` to force mock primary failure (demo/test fallback). | `0` |
| `OTEL_CONSOLE` | `1` to enable OpenTelemetry console exporter. | `0` |
| `LATENCY_SLA_MS` | p95 latency SLA for eval gate. | `8000` |
| `DB_PATH` | SQLite DB path (read at call time). | `gateway.db` |

## Example curl commands

Health:
```bash
curl -s http://127.0.0.1:8000/health
```

Generate (v1):
```bash
curl -s -X POST http://127.0.0.1:8000/v1/generate \
  -H "Content-Type: application/json" \
  -d '{"input":"Users cannot login due to SSO auth token expiration","prompt_version":"v1"}' | jq
```

Generate (v2):
```bash
curl -s -X POST http://127.0.0.1:8000/v1/generate \
  -H "Content-Type: application/json" \
  -d '{"input":"Production database replica lag increasing and SQL queries timing out","prompt_version":"v2"}' | jq
```

Metrics:
```bash
curl -s http://127.0.0.1:8000/metrics | head
```

Dashboard:
- Open `http://127.0.0.1:8000/dashboard` in a browser (auto-refreshes every 5s).

## Demo: fallback
1. Start server with mock primary failure:
   ```bash
   MOCK_FAIL_PRIMARY=1 LLM_MOCK=1 uvicorn app.main:app
   ```
2. Send a request:
   ```bash
   curl -s -X POST http://127.0.0.1:8000/v1/generate \
     -H "Content-Type: application/json" \
     -d '{"input":"Network DNS timeout causing connectivity issues"}' | jq '.model,.fallback'
   ```
3. Expect `fallback: true` and the fallback model name. `/metrics` will increment `llm_fallbacks_total`.

## Demo: guardrail
```bash
curl -s -X POST http://127.0.0.1:8000/v1/generate \
  -H "Content-Type: application/json" \
  -d '{"input":"Contact admin@example.com, key AIzaSyDUMMYDUMMYDUMMYDUMMYDUMMYDUMMYDUM, phone +91 9876543210 about database outage"}' | jq
```
- Response includes `redactions` counts per type.
- `/dashboard` and `/api/stats` show only the redacted prompt (raw values never stored/logged).

## How the CI gate works
- Workflow: `.github/workflows/eval.yml` (on push and pull_request).
- Installs deps, runs `pytest`, then runs `python evals/run_eval.py`.
- Uses `GEMINI_API_KEY` repo secret if present; otherwise runs in mock mode (`LLM_MOCK=1`).
- Eval fails (exit code 1) if: JSON validity < 100%, category accuracy < 85%, or p95 latency > `LATENCY_SLA_MS`.
- Uploads `evals/results.json` as an artifact.

## Results
Measured 2026-11-16 (reproducible). Full details in [`BENCHMARKS.md`](BENCHMARKS.md).

| Metric | Value |
|---|---:|
| **Tests** | `pytest -q`: **15 passed, 0 failed (100%)** |
| **Eval (mock, 20 cases)** JSON validity | **100.0%** (20/20) |
| **Eval (mock, 20 cases)** category accuracy | **85.0%** (17/20) |
| **Eval (mock) p50 latency** | **13.08 ms** |
| **Eval (mock) p95 latency** | **25.34 ms** |
| **Eval (mock) total estimated cost** | **$0.00011187** (~$0.00559 per 1k requests, linear extrapolation) |
| **Guardrail/PII stress (5 reqs, synthetic secrets)** redaction detection | **100.0%** |
| **Guardrail** redacted before model egress/storage | **100.0%** (no raw markers in stored prompts) |
| **Gateway processing overhead (mock, end-to-end)** | avg **30.53 ms**, p50 **25.56 ms**, p95/max **50.76 ms** |
| **Fallback resilience (10 reqs, `MOCK_FAIL_PRIMARY=1`)** recovery rate | **100.0%** (`primary-mock` → `fallback-mock`) |

**Live Gemini eval (key present in `.env`, `LLM_MOCK=0`):** attempted 20-case run via app; `generateContent` calls did not succeed in this environment (observed `404 NOT_FOUND` "model ... no longer available to new users" for probed model e.g. `gemini-2.5-flash`, and timeouts on other probes), so live JSON validity/accuracy/cost-from-successful-calls could not be collected (**0/20 successful, $0.000000 recorded**). See `BENCHMARKS.md` for exact probe notes. Mock metrics above are fully reproducible without external model access.
