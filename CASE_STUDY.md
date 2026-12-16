# Case study: two defects found by real evaluations

**Project:** LLM Eval Gateway — a FastAPI gateway for IT-operations incident
triage with guardrails, strict output validation, primary/fallback routing,
telemetry and a CI eval gate.

**Why it exists:** an LLM gateway is only as good as the contract it enforces.
This project's story is two times a real evaluation — not a code review — caught
the gateway reporting the wrong thing, and how each defect was fixed with a
minimal change that kept the validation contract strict.

**Repository state at publication:** commit `70c37fa` · 71 tests passing.

---

## Defect 1 — the schema-contract failure (0/20 valid)

### What happened

The first real evaluation of `ollama:qwen3:14b` on the office PC
(Intel i9-14900KS, 32 GB RAM, RTX 5060 Ti 16 GB, 100% GPU offloading) failed
**every one of the 20 cases**:

| Metric | Observed |
|---|---:|
| Schema validity | **0%** (0/20) |
| Category accuracy | **0%** (0/20) |
| p95 latency | 15337.19 ms |
| Recorded token usage | **0 / 0** |
| Recorded fallbacks | **0 / 20** |
| Error | `invalid_model_output` ×20 |

Raw evidence: `benchmarks/results_20261216T040744Z_ollama-qwen3-14b_live.json`

A direct JSON API smoke test of the same model succeeded, so the model, GPU and
Ollama server were all fine. The defect was in the **contract between the prompt
and the validator**.

### Root cause

1. **The prompt never stated the severity vocabulary.** The runner sends
   `prompt_version: "v1"`, and `validate_triage_output()` enforces
   `severity ∈ {P1…P4}` for *every* prompt version — but only the `v2` prompt
   mentioned it. The `v1` prompt constrained `category` and nothing else, so the
   model was free to answer `"severity": "high"`, which is the natural way for a
   model to triage an incident. Perfectly valid JSON, rejected by strict
   validation, 20 times out of 20.
2. **Ollama was asked for `format: "json"`,** which only guarantees the response
   is *some* JSON. Nothing constrained the emitted values to the contract, so
   step 1 was not merely likely — it was unconstrained.

### Why the telemetry read "0 tokens, 0 fallbacks"

Two reporting bugs hid what had actually happened:

- The error response carried only `{error, message}`, and the eval runner read
  only `error`. The fallback **had** been attempted, but nothing propagated it.
- Provider usage was discarded: `_parse_json_object()` and
  `validate_triage_output()` raised *before* `prompt_eval_count`/`eval_count`
  were attached to the exception, so every failure reported zeros even though
  the provider had answered and consumed tokens.

### Resolution (minimal, no weakening of validation)

- The `v1` prompt now states `severity must be one of: P1, P2, P3, P4` — the
  prompt declares the contract it is actually held to.
- Ollama requests now send a **JSON schema** as `format` (enum-constrained
  `category` and `severity`, all four keys `required`,
  `additionalProperties: false`), so the decoder *cannot* emit a value outside
  the contract. `think: false` keeps qwen3 from spending latency on hidden
  reasoning.
- `OutputValidationError` carries provider-reported usage; the error `detail`
  now includes `model`, `fallback`, `input_tokens`, `output_tokens`; the runner
  reads them; `TOKENS_TOTAL` is incremented on the failure path too.

Validation itself was **not** relaxed: the same categories, severities and
required fields are enforced exactly as before. Regression guards were added
(prompt states the severity vocabulary; the Ollama schema mirrors the validation
contract; a failed request reports its real fallback and usage).

### Result

Same dataset, same prompt version, same validation contract, same hardware:

| Metric | Before | After |
|---|---:|---:|
| Schema validity | 0% (0/20) | **100%** (20/20) |
| Category accuracy | 0% (0/20) | **100%** (20/20) |
| p95 latency | 15337.19 ms | **6699.76 ms** |
| Fallbacks recorded | 0 (unreported) | **0/20** (correct — none needed) |
| Token usage recorded | 0 / 0 | **1949 / 1426** |

Artifact: `benchmarks/results_20261216T042815Z_ollama-qwen3-14b_live.json`

Two local reproductions preserved alongside it — one against a stand-in endpoint
returning an out-of-contract `severity` (`…T042323Z…`), one against an
unreachable endpoint (`…T042249Z…`) — show the same failure modes without
touching a model. See `BENCHMARKS.md` §4.

---

## Defect 2 — a missing model skipped the fallback

### What happened

Configuring a deliberately non-existent primary model:

```
PRIMARY_MODEL = ollama:nonexistent-model
FALLBACK_MODEL = ollama:qwen3:14b
```

all 20 requests returned `provider_not_configured` **without ever attempting
the fallback** — even though a perfectly good model was configured one line
below.

### Root cause

Ollama answers a missing model with HTTP 404 + `{"error": "model '…' not found"}`.
That mapped to `httpx.HTTPStatusError(404)` → `provider_not_configured` (503),
and the retry policy correctly classifies 4xx as **non-retryable**. The same
non-retryable flag also gated the fallback, so a model that *could never succeed*
blocked the one mechanism designed to recover from it.

### Resolution (only this error path changed)

An Ollama *model-not-found* response is now marked **fallback-eligible**:

1. the primary is attempted **exactly once** — no retries of a model that does
   not exist;
2. the configured fallback is attempted **exactly once**;
3. `llm_fallbacks_total` increments as for any other fallback;
4. success returns the normal validated response with `fallback: true` and the
   actual serving model;
5. failure returns the existing sanitized error (`provider_not_configured`,
   503) — no raw provider text.

Every other retry rule, error code and provider path is untouched. Tests went
from 69 to **71**, covering: missing primary → successful fallback, missing
primary → failed fallback → safe error, and exactly one primary attempt plus
one fallback attempt.

### Result

| Metric | Value |
|---|---:|
| Successful fallbacks | **20/20** |
| Schema validity | **100%** (20/20) |
| Category accuracy | **100%** (20/20) |
| p95 latency | **6583.36 ms** |
| Primary attempts | 1 per request (no retry of the missing model) |

Artifact: `benchmarks/results_20261216T051223Z_ollama-nonexistent-model_live.json`
(rows record `model: ollama:qwen3:14b`, `fallback: true`)

---

## Final outcomes (2026-12-16)

| Run | Mode | Schema validity | Category accuracy | p95 latency | Fallback | Result |
|---|---|---:|---:|---:|---:|---|
| Gemini — `gemini-3-flash-preview` primary + `gemini-flash-lite-latest` fallback | live | **100%** (20/20) | **100%** (20/20) | 5510.55 ms | 11/20 (9 primary, 11 fallback) | PASS |
| Ollama — `qwen3:14b` | live | **100%** (20/20) | **100%** (20/20) | 6699.76 ms | 0/20 | PASS |
| Ollama — forced failover (`nonexistent-model` → `qwen3:14b`) | live | **100%** (20/20) | **100%** (20/20) | 6583.36 ms | 20/20 | PASS |
| Offline mock — deterministic classifier | mock | **100%** (20/20) | 85.0% (17/20) | 20.93 ms | 0/20 | PASS |

- **Tests:** 71 passed, 0 failed. **CI:** GitHub Actions `Eval` run #5
  (`70c37fa`) succeeded.
- The three live runs are **60 successful responses across three runs of the same
  20-case dataset**, not 60 unique incidents.
- The Gemini row is a **primary/fallback configuration**, not a single-model
  benchmark, and **live cross-provider failover (Gemini ↔ Ollama) was not
  tested**.
- Token totals cover the final recorded attempt per request; earlier failed
  attempts are excluded.
- 100% accuracy holds for **this 20-case dataset and prompt `v1` only** — not a
  claim of production-scale reliability.

Full methodology, hardware, artifact inventory and limitations:
[`BENCHMARKS.md`](BENCHMARKS.md) · Raw artifacts: [`benchmarks/`](benchmarks/)
