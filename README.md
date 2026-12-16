# LLM Eval Gateway

A small FastAPI gateway that fronts LLM providers for IT-operations incident
triage: it redacts sensitive input, routes each request to a primary model with
bounded retries and a fallback, strictly validates the structured response,
records telemetry, and gates every change in CI with a dataset-driven
evaluation.

It is deliberately easy to clone and run: one `uvicorn` command starts the
service, one Python command runs the full evaluation **in-process** (no server,
no port), and a deterministic mock mode makes the whole thing reproducible with
zero API cost.

## Features

- **Guardrails before egress** — redacts emails, API keys (`AIza…`, `sk-…`,
  `ghp_…`, `AKIA…`), SSN/Aadhaar-style IDs and phone numbers *before* any model
  call or storage; only redacted text is logged or displayed.
- **Strict output contract** — responses must be JSON with `category`,
  `severity`, `summary`, `next_step`; categories come from a fixed vocabulary
  and severity from `P1`–`P4`, with whitespace/case normalisation.
- **Three providers behind one interface** — Gemini (`GEMINI_API_KEY`),
  local Ollama (`ollama:<model>` prefix, never pulls/downloads a model), and an
  explicit mock (`LLM_MOCK=1` — the only switch that enables it).
- **Bounded resilience** — 2 primary attempts with exponential backoff, then
  exactly 1 fallback attempt; malformed output is retryable, configuration
  errors and non-429 4xx fail fast.
- **Structured Ollama output** — requests a JSON *schema* (not the loose
  `format:"json"`) so the decoder cannot emit a value outside the contract.
- **Telemetry** — SQLite request log, Prometheus metrics, OpenTelemetry spans
  (optional console exporter), plus a self-refreshing HTML dashboard.
- **Eval + CI gate** — 20-case dataset, timestamped raw JSON artifacts, and a
  GitHub Actions workflow that fails the build on quality regression.

## Architecture

```mermaid
flowchart TD
    Client["Client / CI / eval runner"] -->|"POST /v1/generate"| Guard["Guardrails<br/>redact PII + secrets, count by type"]
    Guard -->|"redacted prompt only"| Router["Resilient router<br/>2 primary attempts + backoff"]
    Router -->|"model without 'ollama:'"| Gemini["Gemini API"]
    Router -->|"model prefixed 'ollama:'"| Ollama["Local Ollama /api/chat<br/>schema-constrained, never pulls"]
    Router -->|"LLM_MOCK = 1"| Mock["Deterministic mock classifier"]
    Router -->|"retryable failure"| FB["Fallback model<br/>exactly 1 attempt"]
    Gemini --> Validate["Parse + strict validation<br/>categories, P1-P4, required fields"]
    Ollama --> Validate
    Mock --> Validate
    FB --> Validate
    Validate -->|"ok"| OK["200 + output, model, tokens, cost"]
    Validate -->|"rejected"| Err["Safe structured error<br/>code + HTTP status only"]
    OK --> SQLite[("SQLite telemetry")]
    OK --> Prom["Prometheus /metrics"]
    OK --> OTel["OpenTelemetry spans"]
    SQLite --> Stats["/api/stats"] --> Dash["/dashboard (auto-refresh)"]
    Runner["evals/run_eval.py<br/>in-process ASGI TestClient"] -.->|"drives the app"| Client
    CI["GitHub Actions: pytest + eval gate"] -.-> Runner
```

## Setup

```bash
cd llm-eval-gateway
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # optional: add GEMINI_API_KEY for live Gemini calls
uvicorn app.main:app --reload
```

App: `http://127.0.0.1:8000` · Dashboard: `http://127.0.0.1:8000/dashboard`

### Environment variables

| Variable | Description | Default |
|---|---|---|
| `GEMINI_API_KEY` | Required for live Gemini calls. Missing while live → `provider_not_configured`, never a silent mock. | empty |
| `PRIMARY_MODEL` | Primary model. No `ollama:` prefix → Gemini; `ollama:<name>` → local Ollama. | `gemini-1.5-flash` |
| `FALLBACK_MODEL` | Fallback model, same routing rules. | `gemini-1.5-flash-8b` |
| `OLLAMA_URL` | Base URL of a running Ollama server. | `http://127.0.0.1:11434` |
| `OLLAMA_MODEL` | Used when a model is `ollama:` with nothing after the colon. | `llama3.2` |
| `LLM_MOCK` | `1` enables the mock classifier — the **only** switch that does. | `0` |
| `MOCK_FAIL_PRIMARY` | `1` forces mock primary failure (fallback demo; mock mode only). | `0` |
| `OTEL_CONSOLE` | `1` enables the OpenTelemetry console exporter. | `0` |
| `LATENCY_SLA_MS` | p95 latency SLA for the eval gate. | `8000` |
| `DB_PATH` | SQLite DB path. | `gateway.db` |

### Providers and cost

| Provider | Selected by | Credentials | Reported cost |
|---|---|---|---|
| Gemini | any model name **without** an `ollama:` prefix | `GEMINI_API_KEY` | estimated from `PRICE_TABLE_USD_PER_MILLION` (approximate) |
| Ollama | model name prefixed `ollama:` | none | always `$0` (local inference) |
| Mock | `LLM_MOCK=1` | none | always `$0` (no API call) |

## Demo commands

```bash
# Health
curl -s http://127.0.0.1:8000/health

# Triage, prompt v1
curl -s -X POST http://127.0.0.1:8000/v1/generate \
  -H "Content-Type: application/json" \
  -d '{"input":"Users cannot login due to SSO auth token expiration","prompt_version":"v1"}' | jq

# Triage, prompt v2 (adds a <25-word summary rule)
curl -s -X POST http://127.0.0.1:8000/v1/generate \
  -H "Content-Type: application/json" \
  -d '{"input":"Production database replica lag increasing and SQL queries timing out","prompt_version":"v2"}' | jq

# Guardrail: PII/secret redaction before the model call
curl -s -X POST http://127.0.0.1:8000/v1/generate \
  -H "Content-Type: application/json" \
  -d '{"input":"Contact admin@example.com, key AIzaSyDUMMYDUMMYDUMMYDUMMYDUMMYDUMMYDUM, phone +91 9876543210 about database outage"}' | jq

# Metrics
curl -s http://127.0.0.1:8000/metrics | head
```

**Fallback demo** — start the server with a forced primary failure, then send one
request:

```bash
MOCK_FAIL_PRIMARY=1 LLM_MOCK=1 uvicorn app.main:app
curl -s -X POST http://127.0.0.1:8000/v1/generate \
  -H "Content-Type: application/json" \
  -d '{"input":"Network DNS timeout causing connectivity issues"}' | jq '.model,.fallback'
```

Expect `fallback: true` with the fallback model name; `llm_fallbacks_total`
increments in `/metrics`.

**Single request per live provider** (start `uvicorn` with the matching env):

```bash
# Gemini
GEMINI_API_KEY="$GEMINI_API_KEY" LLM_MOCK=0 PRIMARY_MODEL=gemini-3-flash-preview \
  uvicorn app.main:app
curl -s -X POST http://127.0.0.1:8000/v1/generate \
  -H "Content-Type: application/json" \
  -d '{"input":"Production database replica lag increasing","prompt_version":"v2"}' | jq

# Local Ollama (no Gemini key needed; model must already be present)
LLM_MOCK=0 OLLAMA_URL=http://127.0.0.1:11434 PRIMARY_MODEL=ollama:llama3.2 \
  uvicorn app.main:app
curl -s -X POST http://127.0.0.1:8000/v1/generate \
  -H "Content-Type: application/json" \
  -d '{"input":"Production database replica lag increasing","prompt_version":"v2"}' | jq
```

## Running the evaluation

**The runner starts the gateway itself — no separate server is required.**
`evals/run_eval.py` imports `app.main:app` and drives it **in-process** through
`fastapi.testclient.TestClient` (same Python process, no port opened). Do not
start `uvicorn` for an eval run.

Mock mode must be explicit: the runner never infers mock from missing
credentials, so an unconfigured live run fails loudly instead of silently
mocking.

Each run writes a **new timestamped file** to `evals/results/` and never
overwrites a previous one: `results_<UTC-timestamp>_<model>_<mode>.json`
(model name sanitised so the filename is Windows-safe). Curated copies of the
published artifacts live in [`benchmarks/`](benchmarks/) — see
[`BENCHMARKS.md`](BENCHMARKS.md) for the inventory.

```bash
# 1) Offline mock eval (free, deterministic)
LLM_MOCK=1 python evals/run_eval.py

# 2) Live Gemini eval (uses your key -> incurs Gemini API cost)
GEMINI_API_KEY="$GEMINI_API_KEY" LLM_MOCK=0 \
PRIMARY_MODEL=gemini-3-flash-preview FALLBACK_MODEL=gemini-flash-lite-latest \
python evals/run_eval.py

# 3) Live local Ollama eval (no API cost; Ollama must already be running
#    with the model present — nothing is downloaded)
OLLAMA_URL=http://127.0.0.1:11434 LLM_MOCK=0 \
PRIMARY_MODEL=ollama:qwen3:14b FALLBACK_MODEL=ollama:qwen3:14b \
python evals/run_eval.py
```

### Windows PowerShell — `ollama:qwen3:14b`

```powershell
cd C:\path\to\llm-eval-gateway
.\.venv\Scripts\Activate.ps1
ollama list                     # must already list qwen3:14b (nothing is pulled)

$env:LLM_MOCK       = "0"
$env:OLLAMA_URL     = "http://127.0.0.1:11434"
$env:PRIMARY_MODEL  = "ollama:qwen3:14b"
$env:FALLBACK_MODEL = "ollama:qwen3:14b"
$env:OTEL_CONSOLE   = "0"
$env:LATENCY_SLA_MS = "8000"

python .\evals\run_eval.py      # 20 cases, in-process
```

Notes: use `$env:NAME = "value"` (`export` and `NAME=value cmd` are bash-only);
`GEMINI_API_KEY` is not required for `ollama:` models; `ollama:` requests send
`think:false` so qwen3 skips hidden reasoning; results land in
`.\evals\results\results_<timestamp>_ollama-qwen3-14b_live.json`.

### Diagnosing a live Ollama failure

If a live run reports `invalid_model_output`, inspect one **raw** response with
the exact prompt and request body the gateway sends — this bypasses the
gateway, so what it prints is the model's real output:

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
    required             = @("category","severity","summary","next_step")
    additionalProperties = $false
  }
  stream  = $false
  think   = $false
  options = @{ temperature = 0 }
} | ConvertTo-Json -Depth 8

$resp = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/chat" `
  -Method Post -ContentType "application/json" -Body $body

$resp.message.content
"prompt_eval_count=$($resp.prompt_eval_count) eval_count=$($resp.eval_count) total_duration=$($resp.total_duration)"
```

What to look for: a `severity` outside `P1`–`P4` or a missing key (what fails
strict validation — the gateway now sends a JSON *schema* so the decoder cannot
emit those), prose/markdown around the object, or `prompt_eval_count`/`eval_count`
of `0` (the token counts the eval records).

## Error responses

Failures return a safe structured `detail`. Raw provider exception text, URLs
and credentials are never written to responses, SQLite logs, Prometheus or OTel
spans. Failed requests still report the model tried, `fallback`, and any
provider-reported token usage, so callers never record bogus zeros.

| `detail.error` | HTTP | Meaning |
|---|---|---|
| `provider_not_configured` | 503 | missing credentials/config, or a 404 model/endpoint lookup |
| `provider_rate_limited` | 503 | provider returned 429 |
| `provider_timeout` | 504 | provider timed out |
| `provider_unavailable` | 502 | provider returned 5xx |
| `provider_rejected_request` | 502 | non-retryable 4xx |
| `provider_unreachable` | 502 | connection/DNS/protocol failure |
| `invalid_model_output` | 502 | response failed strict validation after retries + fallback |
| `generation_failed` | 502 | unclassified failure |

**Retry policy:** 2 primary attempts with exponential backoff, then 1 fallback
attempt — applied to timeouts, connection errors, 429/5xx, and malformed or
invalid model output. Configuration errors and 4xx rejections fail fast. An
Ollama *model-not-found* response is never retried on the primary: the fallback
is attempted exactly once instead.

## Final benchmark comparison

Full methodology, hardware, configurations and limitations:
[`BENCHMARKS.md`](BENCHMARKS.md) · Narrative of the two defects found and fixed:
[`CASE_STUDY.md`](CASE_STUDY.md) · Raw artifacts: [`benchmarks/`](benchmarks/)

| Run | Mode | Configuration | Schema validity | Category accuracy | p95 latency | Fallback | Result |
|---|---|---|---:|---:|---:|---:|---|
| Gemini | **live** | primary `gemini-3-flash-preview` + fallback `gemini-flash-lite-latest` | 100% (20/20) | 100% (20/20) | 5510.55 ms | 11/20 (9 primary, 11 fallback) | PASS |
| Ollama | **live** | `ollama:qwen3:14b` (primary = fallback) | 100% (20/20) | 100% (20/20) | 6699.76 ms | 0/20 | PASS |
| Ollama forced failover | **live** | primary `ollama:nonexistent-model` → fallback `ollama:qwen3:14b` | 100% (20/20) | 100% (20/20) | 6583.36 ms | 20/20 | PASS |
| Offline mock | **mock** | deterministic keyword classifier (no model call) | 100% (20/20) | 85.0% (17/20) | 20.93 ms | 0/20 | PASS |
| Initial Ollama run | **live** | `ollama:qwen3:14b` — *before* the schema-contract fix | 0% (0/20) | 0% (0/20) | 15337.19 ms | 0/20 recorded | FAIL |

Read these numbers with the caveats in [BENCHMARKS.md](BENCHMARKS.md):

- The three live runs total **60 successful responses** — three runs of the
  **same 20-case dataset**, not 60 unique incidents.
- The Gemini row is a **primary/fallback configuration**, not a single-model
  benchmark; 11 responses came from the fallback model.
- **Live cross-provider failover (Gemini ↔ Ollama) was not tested.** The forced
  failover run exercises Ollama → Ollama only.
- 100% accuracy is on this 20-case dataset only; it is not a claim of
  production-scale reliability.
- Live and mock results are different things: the mock uses a keyword heuristic
  (hence 85% accuracy) and makes no model call.

## CI gate

Workflow: [`.github/workflows/eval.yml`](.github/workflows/eval.yml), on push
and pull request.

1. Install dependencies → `python -m pytest -q`
2. `python evals/run_eval.py` — uses the `GEMINI_API_KEY` repo secret if
   present, otherwise runs explicitly in mock mode (`LLM_MOCK=1`)
3. Fails if JSON validity < 100%, category accuracy < 85%, or p95 >
   `LATENCY_SLA_MS`
4. Uploads `evals/results/` (one timestamped file per run) as an artifact

Latest status: **Eval #5 (`70c37fa`) — success**, 2026-12-16.

## Project layout

```
app/            FastAPI app: guardrails, providers, router, telemetry, dashboard
evals/          dataset.jsonl (20 cases), run_eval.py, timestamped results/
tests/          71 pytest tests (validation, resilience, providers, eval runner)
benchmarks/     byte-identical copies of the published eval artifacts
BENCHMARKS.md   methodology, hardware, results, limitations
CASE_STUDY.md   the two production defects and how they were resolved
```
