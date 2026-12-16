# Benchmarks — final results

**Repository state:** commit `70c37fa` · **Date of final runs:** 2026-12-16
**Test suite:** `python -m pytest -q` → **71 passed, 0 failed** (1 pre-existing
starlette/anyio deprecation warning, unrelated to this project)
**CI:** GitHub Actions `Eval` workflow — run **#5 (`70c37fa`) succeeded**
(2026-12-16, 18 s). Runs #2–#4 also succeeded; run #1 (2026-11-16) failed and is
superseded.

All published raw artifacts are byte-identical copies of the files produced by
the runner, preserved under [`benchmarks/`](benchmarks/). Nothing was
reconstructed, edited or re-generated; each copy was verified with `cmp` against
its source and scanned for secrets and local paths before committing.

---

## 1) Evaluation methodology

| Aspect | Detail |
|---|---|
| Dataset | `evals/dataset.jsonl` — **20 cases**, each `{id, input, expected_category}`. Unchanged throughout; never expanded. |
| Prompt version | **`v1`** for every run reported here (the runner posts `prompt_version: "v1"`). |
| Validation contract | `validate_triage_output()`: all four keys present and non-empty (`category`, `severity`, `summary`, `next_step`), `category` ∈ 8-value vocabulary, `severity` ∈ `P1`–`P4`, case/whitespace normalisation. Applied identically to every provider and mode. |
| Runner | `evals/run_eval.py`, **in-process** (`from app.main import app` + `fastapi.testclient.TestClient`) — no separate server, no port, temp SQLite DB. |
| Latency | Measured per request around the HTTP call; **p95** via `statistics.quantiles(values, n=20)[18]`. |
| Pass gate | JSON validity **= 100%**, category accuracy **≥ 85%**, p95 **≤ `LATENCY_SLA_MS` (8000 ms)** → `PASS`, otherwise exit code 1. |
| Artifacts | One timestamped file per run: `evals/results/results_<UTC>_<model>_<mode>.json`, never overwritten. |
| Cost control | Live Gemini run executed against the **free tier** (both models listed as *Free of charge*) and confirmed before execution. Ollama runs are local ($0). Mock runs make no model call ($0). No model was ever pulled or downloaded. |

**Live vs mock:** `mode: live` means a real provider answered. `mode: mock`
means the deterministic keyword classifier ran and **no model was called** —
mock numbers are a reproducibility/regression signal, not model quality.

---

## 2) Hardware and model configurations

### Hardware

| Run group | Host |
|---|---|
| Ollama runs (final + forced failover + initial failed run) | Windows office PC — **Intel i9-14900KS, 32 GB RAM, RTX 5060 Ti 16 GB, 100 % GPU offloading** |
| Gemini live run | macOS workstation (network-bound to Google's API; local hardware not on the critical path) |
| Offline mock runs | macOS workstation (no network, no model) |

### Model configurations

| Configuration | Values |
|---|---|
| Gemini primary | `PRIMARY_MODEL=gemini-3-flash-preview` |
| Gemini fallback | `FALLBACK_MODEL=gemini-flash-lite-latest` |
| Gemini request settings | `responseMimeType: application/json`, `temperature: 0`, `LLM_MOCK=0`, key from local `.env` (value never recorded) |
| Ollama model | `PRIMARY_MODEL=FALLBACK_MODEL=ollama:qwen3:14b`, `OLLAMA_URL=http://127.0.0.1:11434` |
| Ollama request settings | `format` = JSON **schema** (enum-constrained `category`/`severity`, `required` all four keys, `additionalProperties: false`), `stream: false`, `think: false`, `options.temperature: 0` |
| Forced-failover config | `PRIMARY_MODEL=ollama:nonexistent-model`, `FALLBACK_MODEL=ollama:qwen3:14b` |
| Mock config | `LLM_MOCK=1`, deterministic classifier; the `model` field in mock artifacts is a label only |

---

## 3) Final results

### 3a) Live runs (real providers)

| Run | Artifact | Schema validity | Category accuracy | p95 latency | Token usage (in/out) | Fallback | Result |
|---|---|---:|---:|---:|---:|---:|---|
| **Gemini** (primary + fallback) | `benchmarks/results_20261216T052051Z_gemini-3-flash-preview_live.json` | **100%** (20/20) | **100%** (20/20) | **5510.55 ms** | 1546 / 1374 | **11/20** (9 primary, 11 fallback) | **PASS** |
| **Ollama** `qwen3:14b` | `benchmarks/results_20261216T042815Z_ollama-qwen3-14b_live.json` | **100%** (20/20) | **100%** (20/20) | **6699.76 ms** | 1949 / 1426 | **0/20** | **PASS** |
| **Ollama forced failover** | `benchmarks/results_20261216T051223Z_ollama-nonexistent-model_live.json` | **100%** (20/20) | **100%** (20/20) | **6583.36 ms** | 1949 / 1426 | **20/20** | **PASS** |

The three live runs produced **60 successful responses** — that is **three runs
of the same 20-case dataset, not 60 unique incidents**.

- **Gemini is a primary/fallback configuration, not a single-model benchmark:**
  9 responses came from `gemini-3-flash-preview` and 11 from
  `gemini-flash-lite-latest` (both recorded per row in the artifact).
- **Live cross-provider failover (Gemini ↔ Ollama) was not tested.** The forced
  failover run is Ollama → Ollama (`nonexistent-model` → `qwen3:14b`); the
  Gemini run's fallbacks are Gemini → Gemini.
- The reason those 11 Gemini requests fell back is **not recorded and not
  asserted**: the artifact stores the successful response only, so no cause is
  speculated here.
- **Token usage excludes earlier failed attempts** — each row reports the
  recorded (final) attempt's `promptTokenCount`/`candidatesTokenCount`; retries
  and pre-fallback attempts within the same request are not summed.

### 3b) Offline mock run (no model call)

| Metric | Value |
|---|---:|
| Artifact | `benchmarks/results_20261216T052453Z_gemini-1.5-flash_mock.json` |
| Mode | **mock** (`LLM_MOCK=1`, deterministic keyword classifier) |
| Schema validity | **100%** (20/20) |
| Category accuracy | **85.0%** (17/20) — the heuristic misclassifies 3 cases by design |
| p95 latency | **20.93 ms** |
| Token usage | 212 / 320 (estimated locally; no API call) |
| Fallback | 0/20 |
| Cost | **$0.00000000** |
| Result | **PASS** |

Mock p95 varies slightly between runs on the same machine (20.20 / 23.09 / 25.92
ms across earlier runs); accuracy is deterministic and always 85%.

---

## 4) Failed evaluations (documented separately from the final runs)

These runs are **not** part of the final results above. They are preserved as
evidence of the defects that were found and fixed — see
[`CASE_STUDY.md`](CASE_STUDY.md).

| Run | Artifact | What it was | Schema validity | Accuracy | p95 | Errors |
|---|---|---|---:|---:|---:|---|
| **Initial Ollama run (office PC)** | `benchmarks/results_20261216T040744Z_ollama-qwen3-14b_live.json` | The first real `qwen3:14b` evaluation, **before** the schema-contract fix | **0%** (0/20) | 0% (0/20) | 15337.19 ms | `invalid_model_output` ×20; 0 tokens and 0 fallbacks recorded |
| Local diagnostic reproduction | `benchmarks/results_20261216T042323Z_ollama-qwen3-14b_live.json` | Local reproduction of the same defect against a stand-in endpoint returning an out-of-contract `severity` — **not a model evaluation** | 0% (0/20) | 0% (0/20) | 315.08 ms | `invalid_model_output` ×20, 840/540 tokens, 20 fallbacks |
| Local diagnostic reproduction | `benchmarks/results_20261216T042249Z_ollama-qwen3-14b_live.json` | Unreachable-endpoint check confirming failure telemetry (`provider_unreachable`) — **not a model evaluation** | 0% (0/20) | 0% (0/20) | 310.25 ms | `provider_unreachable` ×20, 0/0 tokens, 20 fallbacks |

---

## 5) Artifact inventory (`benchmarks/`)

All files are unmodified copies of runner output (verified byte-identical).

| File | Mode | Status | validity | accuracy | p95 (ms) | fallback |
|---|---|---|---:|---:|---:|---:|
| `results_20261216T052051Z_gemini-3-flash-preview_live.json` | live | **final — Gemini** | 100% | 100% | 5510.55 | 11/20 |
| `results_20261216T042815Z_ollama-qwen3-14b_live.json` | live | **final — Ollama** | 100% | 100% | 6699.76 | 0/20 |
| `results_20261216T051223Z_ollama-nonexistent-model_live.json` | live | **final — forced failover** | 100% | 100% | 6583.36 | 20/20 |
| `results_20261216T052453Z_gemini-1.5-flash_mock.json` | mock | **final — offline mock** | 100% | 85% | 20.93 | 0/20 |
| `results_20261216T040744Z_ollama-qwen3-14b_live.json` | live | failed (pre-fix) | 0% | 0% | 15337.19 | 0/20 |
| `results_20261216T042323Z_ollama-qwen3-14b_live.json` | live | local diagnostic | 0% | 0% | 315.08 | 20/20 |
| `results_20261216T042249Z_ollama-qwen3-14b_live.json` | live | local diagnostic | 0% | 0% | 310.25 | 20/20 |
| `results_20261216T042243Z_gemini-1.5-flash_mock.json` | mock | earlier mock run | 100% | 85% | 25.92 | 0/20 |
| `results_20261216T035533Z_gemini-1.5-flash_mock.json` | mock | earlier mock run | 100% | 85% | 20.20 | 0/20 |
| `results_20261216T035416Z_gemini-1.5-flash_mock.json` | mock | earlier mock run | 100% | 85% | 23.09 | 0/20 |
| `legacy_results_20261215_pre-timestamping.json` | mock | legacy format (source: `evals/results.json`, 2026-12-15; row schema predates timestamping) | 100% | 85% | 24.96 | n/a (not recorded) |

No artifact was missing at the time of publication, so no file had to be
requested or recreated.

---

## 6) Limitations

1. **Dataset size.** 20 cases. The 60 successful live responses are three runs
   of the *same* 20 cases, not 60 unique incidents.
2. **Accuracy scope.** 100% category accuracy holds **only for this dataset and
   prompt `v1`**. It is not evidence of production-scale reliability and is not
   generalised to other incident types, phrasings or languages.
3. **Gemini is a two-model configuration.** Results mix
   `gemini-3-flash-preview` (9) and `gemini-flash-lite-latest` (11); they are not
   a single-model benchmark for either model.
4. **No live cross-provider failover test.** Gemini → Ollama (or the reverse)
   has never been exercised live; only within-provider failover and the
   Ollama → Ollama forced-failover run were observed.
5. **Unexplained Gemini fallbacks.** 11/20 Gemini requests were served by the
   fallback. The artifact records only the successful response, so the cause is
   unknown and no explanation is claimed.
6. **Token accounting.** Totals cover the final recorded attempt per request;
   earlier failed attempts are excluded, so real provider consumption during
   retries is higher than the reported figures.
7. **Single trial per configuration.** One run each for the three live
   configurations — no repeated sampling, no confidence intervals. Latency
   varies with network, thermals and GPU load.
8. **Mock accuracy is not model quality.** The 85% figure comes from a
   deterministic keyword classifier used for CI reproducibility; it makes no
   model call and says nothing about LLM capability.
9. **Estimated cost figures.** Any `cost_usd` produced by the gateway is an
   estimate from a static price table; it is not an invoice. The final Gemini
   run was executed on the free tier and incurred no paid API cost.
10. **CI runs the mock eval.** The GitHub Actions gate has no paid API key in
    repo secrets, so it validates the pipeline and contract, not live model
    quality.

---

## 7) Reproduction

```bash
cd llm-eval-gateway
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 1) test suite
python -m pytest -q                       # 71 passed

# 2) offline mock eval (free, deterministic) -> evals/results/results_*_mock.json
LLM_MOCK=1 python evals/run_eval.py

# 3) live Gemini eval (free tier; loads .env; requires model access for your key)
python3 - <<'PY'
import os, subprocess, sys
for line in open('.env'):
    line = line.strip()
    if not line or line.startswith('#') or '=' not in line: continue
    k, v = line.split('=', 1)
    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
os.environ['LLM_MOCK'] = '0'
os.environ['PRIMARY_MODEL'] = 'gemini-3-flash-preview'
os.environ['FALLBACK_MODEL'] = 'gemini-flash-lite-latest'
raise SystemExit(subprocess.run([sys.executable, 'evals/run_eval.py'], env=os.environ.copy()).returncode)
PY

# 4) live Ollama eval (Windows PowerShell — see README)
#    $env:LLM_MOCK="0"; $env:PRIMARY_MODEL="ollama:qwen3:14b"
#    $env:FALLBACK_MODEL="ollama:qwen3:14b"; $env:OLLAMA_URL="http://127.0.0.1:11434"
#    python .\evals\run_eval.py
```

`evals/results/` holds one timestamped JSON file per run and is gitignored; the
published copies in `benchmarks/` are the evidence of record. Raw stress/instrumented
intermediate output may be generated under `/tmp` (not committed).
