# llm-eval-gateway

A small LLM gateway for IT-operations incident triage: it guards, routes, logs, and monitors calls to the Gemini API, and has a CI eval gate that fails the build on quality regression. Designed to be easy to clone, run with one `uvicorn` command, and demo.

## What it is
- **Guardrails:** redacts emails, API keys (`AIza...`, `sk-...`, `ghp_...`, `AKIA...`), SSN-style IDs, Aadhaar-style 12-digit IDs, and Indian phone numbers before model calls/storage.
- **Prompted triage:** two prompt versions (`v1`, `v2`) that return structured JSON (`category`, `severity`, `summary`, `next_step`), validated strictly (allowed categories, `P1`-`P4` severity, all required fields present).
- **Providers:** Gemini (`GEMINI_API_KEY`) and a minimal local Ollama provider (`ollama:<model>` prefix, `OLLAMA_URL`) alongside the explicit mock.
- **Resilient routing:** primary model with 2 attempts + exponential backoff, then failover once to fallback on timeouts/connection errors/429/5xx **and on malformed or invalid model output**.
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
                       Gemini REST / Ollama  Mock (LLM_MOCK=1)
                             |            |
                             +-----+------+
                                   v
                        +----------+-----------+
                        |  Parse/Validate/Cost |
                        +----+-----------+-----+
                             |           |
                             v           v
                    SQLite (telemetry)  Prometheus /metrics
                             |
                             v
                    /api/stats -> /dashboard
```

## Providers

| Provider | Selected by | Credentials | Reported cost |
|---|---|---|---|
| Gemini | any model name **without** an `ollama:` prefix | `GEMINI_API_KEY` | estimated from `PRICE_TABLE_USD_PER_MILLION` (approximate; unknown models use the `default` rate) |
| Ollama (local) | model name prefixed `ollama:`, e.g. `ollama:llama3.2` | none | always `$0` (local inference) |
| Mock | `LLM_MOCK=1` | none | always `$0` (no API call is made) |

The Ollama provider posts to `$OLLAMA_URL/api/chat` with `format: "json"`. It never
calls the pull endpoint, so **no model is ever downloaded**. Start Ollama yourself and
make sure the model is already present (`ollama list`).

Mock mode is **explicit**: only `LLM_MOCK=1` enables it. A missing key while running
live returns `provider_not_configured` instead of silently serving mock output.

## Error responses

Failures return a safe structured detail. Raw provider exception text, URLs and
credentials are never written to responses, SQLite logs, Prometheus or OTel spans.

| `detail.error` | HTTP | Meaning |
|---|---|---|
| `provider_not_configured` | 503 | live provider missing credentials/config (also a 404 model/endpoint lookup) |
| `provider_rate_limited` | 503 | provider returned 429 |
| `provider_timeout` | 504 | provider timed out |
| `provider_unavailable` | 502 | provider returned 5xx |
| `provider_rejected_request` | 502 | provider returned a non-retryable 4xx |
| `provider_unreachable` | 502 | connection/DNS/protocol failure |
| `invalid_model_output` | 502 | response failed strict validation after retries + fallback |
| `generation_failed` | 502 | unclassified failure |

Retry policy: **2 primary attempts** with exponential backoff, then **1 fallback
attempt**, applied to timeouts, connection errors, 429/5xx and malformed or
invalid model output. Configuration errors and 4xx rejections fail fast (no retry).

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
| `GEMINI_API_KEY` | Gemini API key. **Required for live Gemini calls**; if unset while live, requests fail with `provider_not_configured` (never a silent mock). | empty |
| `PRIMARY_MODEL` | Primary model. Any name without an `ollama:` prefix routes to Gemini; `ollama:<name>` routes to local Ollama. | `gemini-1.5-flash` |
| `FALLBACK_MODEL` | Fallback model, same routing rules as `PRIMARY_MODEL`. | `gemini-1.5-flash-8b` |
| `OLLAMA_URL` | Base URL of a running Ollama server. | `http://127.0.0.1:11434` |
| `OLLAMA_MODEL` | Model name used when a model is `ollama:` with no name after the colon. | `llama3.2` |
| `LLM_MOCK` | `1` to enable the deterministic mock classifier. This is the **only** switch that enables mock mode. | `0` |
| `MOCK_FAIL_PRIMARY` | `1` to force mock primary failure (demo/test fallback; only applies in mock mode). | `0` |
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

## Running the eval

**The runner starts the gateway itself — no separate server is required.**
`evals/run_eval.py` imports `app.main:app` and drives it **in-process** through
`fastapi.testclient.TestClient` (ASGI, same Python process, no port opened).
Do **not** start `uvicorn` for an eval run; you would just have two servers.

Mock mode must be set explicitly — `run_eval.py` never infers mock from missing
credentials, so an unconfigured live run fails loudly instead of silently mocking.

Each run writes a **new timestamped file** to `evals/results/` and never
overwrites a previous one: `results_<UTC-timestamp>_<model>_<mode>.json` (model
name is sanitised so the filename is Windows-safe). Every row records model,
mode, per-request latency, token usage, expected/predicted category, schema
validity and fallback status; the top level adds model, mode, token totals and
fallback count.

```bash
# 1) Mock eval (free, deterministic)
LLM_MOCK=1 python evals/run_eval.py

# 2) Live Gemini eval (uses your key -> incurs Gemini API cost)
GEMINI_API_KEY="$GEMINI_API_KEY" LLM_MOCK=0 \
PRIMARY_MODEL=gemini-3-flash-preview FALLBACK_MODEL=gemini-flash-lite-latest \
python evals/run_eval.py

# 3) Live local Ollama eval (no API cost; Ollama must already be running
#    with the model present — nothing is downloaded)
OLLAMA_URL=http://127.0.0.1:11434 LLM_MOCK=0 \
PRIMARY_MODEL=ollama:llama3.2 FALLBACK_MODEL=ollama:llama3.2 \
python evals/run_eval.py
```

### Windows PowerShell — existing dataset with `ollama:qwen3:14b`

```powershell
# Activate the venv and confirm the model is already present (nothing is pulled)
cd C:\path\to\llm-eval-gateway
.\.venv\Scripts\Activate.ps1
ollama list                     # must already list qwen3:14b

# Point the gateway at the local Ollama provider (no Gemini key needed)
$env:LLM_MOCK       = "0"
$env:OLLAMA_URL     = "http://127.0.0.1:11434"
$env:PRIMARY_MODEL  = "ollama:qwen3:14b"
$env:FALLBACK_MODEL = "ollama:qwen3:14b"
$env:OTEL_CONSOLE   = "0"
$env:LATENCY_SLA_MS = "8000"

# Run the existing evals/dataset.jsonl (20 cases) in-process
python .\evals\run_eval.py
```

PowerShell notes:
- Use `$env:NAME = "value"` — `export NAME=value` and `NAME=value cmd` are bash-only.
- `GEMINI_API_KEY` is **not** required for `ollama:` models.
- Ollama listens on `127.0.0.1:11434` by default; adjust `$env:OLLAMA_URL` if not.
- `ollama:` requests send `think:false`, so qwen3 skips hidden reasoning.
- Results land in `.\evals\results\results_<timestamp>_ollama-qwen3-14b_live.json`.

### Diagnosing a live Ollama failure

If a live Ollama run reports `invalid_model_output`, inspect one **raw**
response with the exact prompt and request body the gateway sends. This
bypasses the gateway entirely, so anything it prints is the model's real output:

```powershell
$system = "You are an IT-ops triage assistant. Return ONLY JSON with keys category, severity, summary, next_step. category must be one of: network, database, storage, auth, deployment, application, security, capacity. severity must be one of: P1, P2, P3, P4."

$body = @{
  model   = "qwen3:14b"
  messages = @(
    @{ role = "system"; content = $system },
    @{ role = "user";   content = "Users report intermittent network latency and packet loss to the VPN gateway." }
  )
  format = @{
    type = "object"
    properties = @{
      category  = @{ type = "string"; enum = @("application","auth","capacity","database","deployment","network","security","storage") }
      severity  = @{ type = "string"; enum = @("P1","P2","P3","P4") }
      summary   = @{ type = "string" }
      next_step = @{ type = "string" }
    }
    required          = @("category","severity","summary","next_step")
    additionalProperties = $false
  }
  stream  = $false
  think   = $false
  options = @{ temperature = 0 }
} | ConvertTo-Json -Depth 8

$resp = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/chat" `
  -Method Post -ContentType "application/json" -Body $body

# 1) the raw model output (this is exactly what the gateway parses)
$resp.message.content
# 2) usage and timings the gateway records
"prompt_eval_count=$($resp.prompt_eval_count) eval_count=$($resp.eval_count) total_duration=$($resp.total_duration)"
```

What to look for:
- A `severity` outside `P1`-`P4` (e.g. `high`/`critical`) or a missing key —
  that is what fails strict validation. The gateway now asks for a JSON
  **schema** (`format` is an object) so the decoder cannot emit those values.
- Text that is not a bare JSON object (prose, markdown fences).
- `prompt_eval_count` / `eval_count` of `0` or absent — those are the token
  counts the eval records; zero here means Ollama did not report usage.

A single gateway request against each provider:

```bash
# Gemini
GEMINI_API_KEY="$GEMINI_API_KEY" LLM_MOCK=0 PRIMARY_MODEL=gemini-3-flash-preview \
  uvicorn app.main:app
curl -s -X POST http://127.0.0.1:8000/v1/generate \
  -H "Content-Type: application/json" \
  -d '{"input":"Production database replica lag increasing","prompt_version":"v2"}' | jq

# Ollama (no Gemini key needed)
LLM_MOCK=0 OLLAMA_URL=http://127.0.0.1:11434 PRIMARY_MODEL=ollama:llama3.2 \
  uvicorn app.main:app
curl -s -X POST http://127.0.0.1:8000/v1/generate \
  -H "Content-Type: application/json" \
  -d '{"input":"Production database replica lag increasing","prompt_version":"v2"}' | jq
```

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
- Uploads `evals/results/` (one timestamped file per run) as an artifact.

## Results
Measured 2026-11-16; test suite, mock eval and mock cost re-verified 2026-12-15. Full details in [`BENCHMARKS.md`](BENCHMARKS.md).

### Live Gemini (passing, 20-case eval)
**Models:** `PRIMARY_MODEL=gemini-3-flash-preview`, `FALLBACK_MODEL=gemini-flash-lite-latest` (validated active for the provided key).

| Metric | Value |
|---|---:|
| **`python evals/run_eval.py` (live)** | **PASS** |
| JSON validity | **100.0%** (20/20) |
| Category accuracy | **100.0%** (20/20) |
| p50 latency | **2738.92 ms** |
| p95 latency | **3430.04 ms** (run_eval: 3708.07 ms, SLA 8000 ms) |
| Total estimated cost | **$0.00067580** (~$0.03379 per 1k requests) |

### Mock comparison (reproducible, deterministic, 20-case eval)
| Metric | Value |
|---|---:|
| JSON validity | **100.0%** (20/20) |
| Category accuracy | **85.0%** (17/20) |
| p50 latency | **13.08 ms** |
| p95 latency | **25.34 ms** |
| Total estimated cost | **$0.00000000** (mock mode makes no API call) |

### Guardrails, resilience, tests
| Metric | Value |
|---|---:|
| **Tests** (`pytest -q`) | **61 passed, 0 failed (100%)** |
| **PII/secrets redaction** (5 synthetic requests) | **100.0% detection**, **100.0% redacted before model egress/storage** |
| **Gateway processing overhead** (mock, end-to-end) | avg **30.53 ms**, p50 **25.56 ms**, p95/max **50.76 ms** |
| **Fallback recovery** (10 reqs, `MOCK_FAIL_PRIMARY=1`) | **100.0%** (`primary-mock` → `fallback-mock`) |
