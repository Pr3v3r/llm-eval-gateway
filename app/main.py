"""FastAPI LLM eval gateway for IT-operations incident triage."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest

from .db import fetch_stats, init_db, log_request
from .guardrails import redact

# --- Prometheus metrics (custom registry for reload/test isolation) ---
REGISTRY = CollectorRegistry()
REQUESTS_TOTAL = Counter(
    "llm_requests_total", "Total LLM requests", ["model", "status"], registry=REGISTRY
)
LATENCY_SECONDS = Histogram(
    "llm_latency_seconds", "LLM request latency in seconds", registry=REGISTRY
)
TOKENS_TOTAL = Counter("llm_tokens_total", "Total tokens", ["direction"], registry=REGISTRY)
COST_USD_TOTAL = Counter("llm_cost_usd_total", "Total estimated cost in USD", registry=REGISTRY)
FALLBACKS_TOTAL = Counter("llm_fallbacks_total", "Total fallback events", registry=REGISTRY)
GUARDRAIL_TRIGGERS_TOTAL = Counter(
    "llm_guardrail_triggers_total", "Guardrail redactions by type", ["type"], registry=REGISTRY
)

# Bounded retry budget: N primary attempts, then a single fallback attempt.
PRIMARY_MAX_ATTEMPTS = 2

# --- OpenTelemetry (console exporter only when OTEL_CONSOLE=1) ---
_tracer_provider: Optional[TracerProvider] = None
tracer = trace.get_tracer("llm-eval-gateway")


def setup_tracing() -> None:
    global _tracer_provider
    if _tracer_provider is not None:
        return
    resource = Resource.create({"service.name": "llm-eval-gateway"})
    provider = TracerProvider(resource=resource)
    if os.getenv("OTEL_CONSOLE", "0") == "1":
        provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
    trace.set_tracer_provider(provider)
    _tracer_provider = provider


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_tracing()
    init_db()
    yield


app = FastAPI(title="llm-eval-gateway", lifespan=lifespan)

SYSTEM_PROMPTS: Dict[str, str] = {
    "v1": (
        "You are an IT-ops triage assistant. Return ONLY JSON with keys "
        "category, severity, summary, next_step. "
        "category must be one of: network, database, storage, auth, deployment, application, security, capacity. "
        "severity must be one of: P1, P2, P3, P4."
    ),
    "v2": (
        "You are an IT-ops triage assistant. Return ONLY JSON with keys "
        "category, severity, summary, next_step. "
        "category must be one of: network, database, storage, auth, deployment, application, security, capacity. "
        "severity must be P1-P4 and summary must be under 25 words."
    ),
}

# Approximate USD pricing per 1M tokens (input/output). Clearly approximate.
PRICE_TABLE_USD_PER_MILLION: Dict[str, Tuple[float, float]] = {
    "gemini-1.5-flash": (0.075, 0.30),
    "gemini-1.5-flash-8b": (0.0375, 0.15),
    "gemini-1.5-pro": (1.25, 5.00),
    "default": (0.10, 0.40),
}

# Strict structured-output contract shared by every prompt version.
VALID_CATEGORIES = frozenset(
    {"network", "database", "storage", "auth", "deployment", "application", "security", "capacity"}
)
VALID_SEVERITIES = frozenset({"P1", "P2", "P3", "P4"})
REQUIRED_OUTPUT_FIELDS = ("category", "severity", "summary", "next_step")

# Ollama structured-output schema: mirrors the strict validation contract so the
# decoder physically cannot emit an unknown category, a non P1-P4 severity, or
# omit a required key. Generic format:"json" only guarantees *some* JSON.
TRIAGE_OUTPUT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "category": {"type": "string", "enum": sorted(VALID_CATEGORIES)},
        "severity": {"type": "string", "enum": sorted(VALID_SEVERITIES)},
        "summary": {"type": "string"},
        "next_step": {"type": "string"},
    },
    "required": list(REQUIRED_OUTPUT_FIELDS),
    "additionalProperties": False,
}


def estimate_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    if model.startswith("ollama:"):
        # Local inference through Ollama does not incur per-token API charges.
        return 0.0
    inp_rate, out_rate = PRICE_TABLE_USD_PER_MILLION.get(
        model, PRICE_TABLE_USD_PER_MILLION["default"]
    )
    return (input_tokens / 1_000_000) * inp_rate + (output_tokens / 1_000_000) * out_rate


class OutputValidationError(ValueError):
    """Model output failed strict schema/enum validation. Retryable."""

    # Provider-reported usage, preserved when known so a failed request still
    # reports the tokens the provider actually consumed.
    input_tokens: int = 0
    output_tokens: int = 0


class ProviderConfigError(RuntimeError):
    """Live provider is not configured. Clear, non-retryable config error."""


# Fixed, secret-free guidance surfaced to clients when a live provider is unset.
PROVIDER_NOT_CONFIGURED_MESSAGE = (
    "GEMINI_API_KEY is not set; provide it for live Gemini calls "
    "or set LLM_MOCK=1 for explicit mock mode"
)


class GenerationError(Exception):
    """Sanitized failure carrying safe messaging plus telemetry context."""

    def __init__(
        self,
        code: str,
        message: str,
        status: int,
        model: str,
        fallback: bool,
        cause: Optional[BaseException] = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.model = model
        self.fallback = fallback
        self.cause = cause
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens


def validate_triage_output(output: Any) -> Dict[str, Any]:
    """Strictly validate the triage JSON contract.

    Rejects non-objects, missing required fields, empty values, unknown
    categories and out-of-range severities. Raises OutputValidationError.
    """
    if not isinstance(output, dict):
        raise OutputValidationError("model output is not a JSON object")
    missing = [f for f in REQUIRED_OUTPUT_FIELDS if f not in output]
    if missing:
        raise OutputValidationError("missing required fields: " + ", ".join(missing))
    for field in REQUIRED_OUTPUT_FIELDS:
        value = output[field]
        if not isinstance(value, str) or not value.strip():
            raise OutputValidationError(f"field '{field}' must be a non-empty string")
    category = output["category"].strip().lower()
    if category not in VALID_CATEGORIES:
        raise OutputValidationError("invalid category value")
    severity = output["severity"].strip().upper()
    if severity not in VALID_SEVERITIES:
        raise OutputValidationError("invalid severity value")
    normalized = dict(output)
    normalized["category"] = category
    normalized["severity"] = severity
    return normalized


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default)


def is_mock_mode() -> bool:
    """Mock mode is explicit: only LLM_MOCK=1 enables it.

    Missing provider credentials never silently select mock mode; the selected
    provider raises a clear configuration error instead.
    """
    return _env("LLM_MOCK", "0") == "1"


def resolve_provider(model: str) -> Tuple[str, str]:
    """Resolve (provider, model_name) from a configured model string.

    `ollama:<name>` routes to the local Ollama provider; anything else routes
    to Gemini. An empty `<name>` falls back to OLLAMA_MODEL.
    """
    if model.startswith("ollama:"):
        name = model.split(":", 1)[1].strip() or _env("OLLAMA_MODEL", "llama3.2")
        return "ollama", name
    return "gemini", model


def _classify_mock(text: str) -> str:
    t = text.lower()
    rules = [
        ("database", ["database", "db", "postgres", "mysql", "sql", "query", "deadlock", "replica", "table"]),
        ("network", ["network", "dns", "latency", "packet", "router", "switch", "vpn", "timeout", "connectivity"]),
        ("storage", ["storage", "disk", "s3", "bucket", "volume", "filesystem", "inode", "ssd"]),
        ("auth", ["auth", "login", "sso", "oauth", "token", "permission", "mfa", "credential", "ldap"]),
        ("deployment", ["deploy", "deployment", "release", "rollout", "ci/cd", "pipeline", "kubernetes", "helm"]),
        ("application", ["application", "app", "service", "api", "exception", "crash", "500", "bug"]),
        ("security", ["security", "breach", "malware", "vulnerability", "intrusion", "phishing", "ransomware", "cve"]),
        ("capacity", ["capacity", "cpu", "memory", "ram", "scaling", "overload", "quota", "throttle"]),
    ]
    for category, keywords in rules:
        if any(k in t for k in keywords):
            return category
    return "application"


async def mock_generate(model: str, prompt: str, prompt_version: str, is_primary: bool) -> Dict[str, Any]:
    if is_primary and _env("MOCK_FAIL_PRIMARY", "0") == "1":
        raise RuntimeError("mock primary failure")
    # small deterministic latency
    await asyncio.sleep(0.01)
    category = _classify_mock(prompt)
    summary = f"{category.capitalize()} incident triage summary"
    if prompt_version == "v2":
        # ensure under 25 words
        summary = f"{category.capitalize()} incident requires triage"
    output = {
        "category": category,
        "severity": "P2",
        "summary": summary,
        "next_step": f"Investigate {category} signals and mitigate impact.",
    }
    input_tokens = max(1, len(prompt.split()))
    output_tokens = max(1, len(json.dumps(output).split()))
    # Mock mode makes no API call, so it must never report a non-zero cost.
    return {
        "output": output,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": 0.0,
    }


def _parse_json_object(text: str) -> Dict[str, Any]:
    """Parse a provider response into a JSON object, tolerating fenced/prose output."""
    if not isinstance(text, str) or not text.strip():
        raise OutputValidationError("model returned an empty response")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            raise OutputValidationError("model did not return valid JSON")
        try:
            parsed = json.loads(match.group(0))
        except json.JSONDecodeError as exc:
            raise OutputValidationError("model did not return valid JSON") from exc
    if not isinstance(parsed, dict):
        raise OutputValidationError("model output is not a JSON object")
    return parsed


async def ollama_generate(model: str, prompt: str, system_prompt: str) -> Dict[str, Any]:
    """Minimal local Ollama provider. Never pulls or downloads models."""
    base_url = _env("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
    url = f"{base_url}/api/chat"
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
        "format": TRIAGE_OUTPUT_SCHEMA,
        "stream": False,
        # qwen3 and other reasoning models waste latency/tokens on hidden
        # thinking; disable it for deterministic structured triage output.
        "think": False,
        "options": {"temperature": 0},
    }
    timeout = httpx.Timeout(30.0, connect=5.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(url, json=body)
    if resp.status_code >= 400:
        exc = httpx.HTTPStatusError(
            f"Ollama error {resp.status_code}", request=resp.request, response=resp
        )
        try:
            provider_error = str(resp.json().get("error") or "")
        except (ValueError, AttributeError):
            provider_error = ""
        if "not found" in provider_error.lower():
            # The configured primary model is not present locally, so retrying it
            # can never succeed: skip primary retries and try the fallback once.
            exc.fallback_eligible = True
        raise exc
    try:
        data = resp.json()
    except json.JSONDecodeError as exc:
        raise OutputValidationError("provider returned a non-JSON body") from exc
    if not isinstance(data, dict):
        raise OutputValidationError("provider returned a non-object JSON body")
    if data.get("error"):
        raise OutputValidationError("provider reported an error response")
    text = (data.get("message") or {}).get("content", "")
    input_tokens = int(data.get("prompt_eval_count", 0) or 0)
    output_tokens = int(data.get("eval_count", 0) or 0)
    try:
        output = _parse_json_object(text)
    except OutputValidationError as exc:
        # The provider answered (and billed); keep its usage for telemetry.
        exc.input_tokens = input_tokens
        exc.output_tokens = output_tokens
        raise
    # Local inference: no per-token API charge.
    return {
        "output": output,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": 0.0,
    }


async def gemini_generate(model: str, prompt: str, system_prompt: str) -> Dict[str, Any]:
    api_key = _env("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise ProviderConfigError(PROVIDER_NOT_CONFIGURED_MESSAGE)
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    body = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0},
    }
    timeout = httpx.Timeout(20.0, connect=10.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(url, headers=headers, json=body)
    if resp.status_code >= 400:
        raise httpx.HTTPStatusError(
            f"Gemini error {resp.status_code}", request=resp.request, response=resp
        )
    try:
        data = resp.json()
    except json.JSONDecodeError as exc:
        raise OutputValidationError("provider returned a non-JSON body") from exc
    candidates = data.get("candidates") or []
    if not candidates:
        raise OutputValidationError("provider returned no candidates")
    parts = (candidates[0].get("content") or {}).get("parts") or [{}]
    usage = data.get("usageMetadata", {}) or {}
    input_tokens = int(usage.get("promptTokenCount", 0) or 0)
    output_tokens = int(usage.get("candidatesTokenCount", 0) or 0)
    try:
        output = _parse_json_object(parts[0].get("text", ""))
    except OutputValidationError as exc:
        exc.input_tokens = input_tokens
        exc.output_tokens = output_tokens
        raise
    return {"output": output, "input_tokens": input_tokens, "output_tokens": output_tokens}


def safe_error(exc: Optional[BaseException]) -> Tuple[str, str, int]:
    """Map an internal failure to a safe (code, message, HTTP status).

    Never embeds raw provider exception text, which may carry URLs,
    credentials, prompts or other sensitive data.
    """
    if exc is None:
        return "generation_failed", "Generation failed", 502
    if isinstance(exc, GenerationError):
        return exc.code, exc.message, exc.status
    if isinstance(exc, ProviderConfigError):
        return "provider_not_configured", PROVIDER_NOT_CONFIGURED_MESSAGE, 503
    if isinstance(exc, OutputValidationError):
        return "invalid_model_output", "Model returned output that failed strict validation", 502
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code if exc.response is not None else 0
        if code == 404:
            return "provider_not_configured", "Configured provider endpoint or model was not found", 503
        if code == 429:
            return "provider_rate_limited", "Provider rate limited the request", 503
        if code >= 500:
            return "provider_unavailable", "Provider is temporarily unavailable", 502
        return "provider_rejected_request", "Provider rejected the request", 502
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "provider_timeout", "Provider did not respond in time", 504
    if isinstance(exc, httpx.TransportError):
        return "provider_unreachable", "Provider could not be reached", 502
    return "generation_failed", "Generation failed", 502


def _is_retryable(exc: Exception) -> bool:
    """Bounded retry policy.

    Transient transport/provider faults and malformed model output are
    retried; configuration errors and client-side rejections are not.
    """
    if isinstance(exc, ProviderConfigError):
        return False
    if isinstance(exc, OutputValidationError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code if exc.response is not None else 0
        return code == 429 or code >= 500
    if isinstance(exc, (httpx.TransportError, TimeoutError)):
        return True
    if isinstance(exc, RuntimeError) and "mock primary failure" in str(exc):
        return True
    return False


def _as_generation_error(
    exc: Optional[BaseException], *, model: str, fallback: bool
) -> GenerationError:
    code, message, status = safe_error(exc)
    return GenerationError(
        code,
        message,
        status,
        model,
        fallback,
        exc,
        input_tokens=getattr(exc, "input_tokens", 0),
        output_tokens=getattr(exc, "output_tokens", 0),
    )


async def call_model(model: str, prompt: str, prompt_version: str, is_primary: bool) -> Dict[str, Any]:
    system_prompt = SYSTEM_PROMPTS[prompt_version]
    if is_mock_mode():
        provider = "mock"
        result = await mock_generate(model, prompt, prompt_version, is_primary)
    else:
        provider, model_name = resolve_provider(model)
        if provider == "ollama":
            result = await ollama_generate(model_name, prompt, system_prompt)
        else:
            result = await gemini_generate(model_name, prompt, system_prompt)
    input_tokens = int(result.get("input_tokens", 0) or 0)
    output_tokens = int(result.get("output_tokens", 0) or 0)
    # Strict structured output validation for every provider and mode.
    try:
        result["output"] = validate_triage_output(result.get("output"))
    except OutputValidationError as exc:
        # The provider did answer (and bill); keep its usage for telemetry.
        exc.input_tokens = input_tokens
        exc.output_tokens = output_tokens
        raise
    result["input_tokens"] = input_tokens
    result["output_tokens"] = output_tokens
    result.setdefault("cost_usd", estimate_cost_usd(model, input_tokens, output_tokens))
    result["provider"] = provider
    return result


async def resilient_generate(
    redacted_prompt: str, prompt_version: str
) -> Tuple[Dict[str, Any], str, bool]:
    primary = _env("PRIMARY_MODEL", "gemini-1.5-flash")
    fallback_model = _env("FALLBACK_MODEL", "gemini-1.5-flash-8b")

    # Primary: bounded attempts with exponential backoff between them.
    last_exc: Optional[Exception] = None
    for attempt in range(PRIMARY_MAX_ATTEMPTS):
        retry = False
        with tracer.start_as_current_span(
            "model_call", record_exception=False, set_status_on_exception=False
        ) as span:
            span.set_attribute("model", primary)
            span.set_attribute("prompt_version", prompt_version)
            span.set_attribute("fallback", False)
            span.set_attribute("attempt", attempt + 1)
            try:
                result = await call_model(primary, redacted_prompt, prompt_version, is_primary=True)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                code, message, _ = safe_error(exc)
                span.set_attribute("error.code", code)
                span.set_attribute("error.type", type(exc).__name__)
                span.set_status(Status(StatusCode.ERROR, message))
                # A missing local model can never succeed on a retry, so go
                # straight to the configured fallback instead.
                retry = (
                    _is_retryable(exc)
                    and not getattr(exc, "fallback_eligible", False)
                    and attempt < PRIMARY_MAX_ATTEMPTS - 1
                )
            else:
                span.set_attribute("input_tokens", result.get("input_tokens", 0))
                span.set_attribute("output_tokens", result.get("output_tokens", 0))
                return result, primary, False
        if retry:
            await asyncio.sleep(0.2 * (2 ** attempt))
            continue
        break

    # Fallback: a single bounded attempt, only after retryable primary failures
    # (or a primary model that does not exist and can never succeed).
    if last_exc is not None and (
        _is_retryable(last_exc) or getattr(last_exc, "fallback_eligible", False)
    ):
        FALLBACKS_TOTAL.inc()
        with tracer.start_as_current_span(
            "model_call", record_exception=False, set_status_on_exception=False
        ) as span:
            span.set_attribute("model", fallback_model)
            span.set_attribute("prompt_version", prompt_version)
            span.set_attribute("fallback", True)
            span.set_attribute("attempt", 1)
            try:
                result = await call_model(fallback_model, redacted_prompt, prompt_version, is_primary=False)
            except Exception as exc:  # noqa: BLE001
                code, message, _ = safe_error(exc)
                span.set_attribute("error.code", code)
                span.set_attribute("error.type", type(exc).__name__)
                span.set_status(Status(StatusCode.ERROR, message))
                raise _as_generation_error(exc, model=fallback_model, fallback=True) from None
            else:
                span.set_attribute("input_tokens", result.get("input_tokens", 0))
                span.set_attribute("output_tokens", result.get("output_tokens", 0))
                return result, fallback_model, True

    raise _as_generation_error(last_exc, model=primary, fallback=False)


@app.get("/health")
async def health() -> Dict[str, str]:
    return {"status": "ok"}


@app.post("/v1/generate")
async def generate(request: Request) -> JSONResponse:
    start = time.perf_counter()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    if not isinstance(body, dict) or "input" not in body or not isinstance(body.get("input"), str):
        raise HTTPException(status_code=400, detail="Body must include string field 'input'")
    prompt_version = body.get("prompt_version", "v1")
    if prompt_version not in SYSTEM_PROMPTS:
        raise HTTPException(status_code=400, detail="Invalid prompt_version")

    redacted_prompt, redactions = redact(body["input"])
    for rtype, count in redactions.items():
        GUARDRAIL_TRIGGERS_TOTAL.labels(type=rtype).inc(count)

    status = "success"
    model_used = _env("PRIMARY_MODEL", "gemini-1.5-flash")
    fallback = False
    output: Dict[str, Any] = {}
    input_tokens = 0
    output_tokens = 0
    with tracer.start_as_current_span(
        "generate_request", record_exception=False, set_status_on_exception=False
    ) as span:
        span.set_attribute("prompt_version", prompt_version)
        try:
            result, model_used, fallback = await resilient_generate(redacted_prompt, prompt_version)
            output = result.get("output", {})
            input_tokens = int(result.get("input_tokens", 0) or 0)
            output_tokens = int(result.get("output_tokens", 0) or 0)
            span.set_attribute("model", model_used)
            span.set_attribute("fallback", fallback)
            span.set_attribute("tokens", input_tokens + output_tokens)
        except Exception as exc:  # noqa: BLE001
            # Log/report only a safe error code: never the raw provider text.
            code, safe_message, http_status = safe_error(exc)
            cause = exc.cause if isinstance(exc, GenerationError) else exc
            span.set_attribute("error.code", code)
            span.set_attribute("error.type", type(cause).__name__)
            span.set_status(Status(StatusCode.ERROR, safe_message))
            status = "error"
            if isinstance(exc, GenerationError):
                model_used = exc.model or model_used
                fallback = exc.fallback
                input_tokens = exc.input_tokens
                output_tokens = exc.output_tokens
            latency_ms = (time.perf_counter() - start) * 1000
            REQUESTS_TOTAL.labels(model=model_used, status=status).inc()
            LATENCY_SECONDS.observe(latency_ms / 1000)
            # A failed request may still have consumed provider tokens.
            TOKENS_TOTAL.labels(direction="input").inc(input_tokens)
            TOKENS_TOTAL.labels(direction="output").inc(output_tokens)
            log_request(
                {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "prompt_version": prompt_version,
                    "model": model_used,
                    "fallback": fallback,
                    "latency_ms": latency_ms,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cost_usd": 0.0,
                    "status": status,
                    "redactions": redactions,
                    "redacted_prompt": redacted_prompt,
                    "response_snippet": f"{code}: {safe_message} [{type(cause).__name__}]",
                }
            )
            raise HTTPException(
                status_code=http_status,
                detail={
                    "error": code,
                    "message": safe_message,
                    "model": model_used,
                    # Failed requests still report what actually happened, so
                    # callers/evals do not record bogus zeros.
                    "fallback": fallback,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                },
            )

    latency_ms = (time.perf_counter() - start) * 1000
    cost_usd = float(result.get("cost_usd") or 0.0)

    REQUESTS_TOTAL.labels(model=model_used, status=status).inc()
    LATENCY_SECONDS.observe(latency_ms / 1000)
    TOKENS_TOTAL.labels(direction="input").inc(input_tokens)
    TOKENS_TOTAL.labels(direction="output").inc(output_tokens)
    COST_USD_TOTAL.inc(cost_usd)

    response_payload = {
        "output": output,
        "model": model_used,
        "fallback": fallback,
        "mode": "mock" if is_mock_mode() else "live",
        "latency_ms": round(latency_ms, 2),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": round(cost_usd, 8),
        "redactions": redactions,
    }
    log_request(
        {
            "ts": datetime.now(timezone.utc).isoformat(),
            "prompt_version": prompt_version,
            "model": model_used,
            "fallback": fallback,
            "latency_ms": latency_ms,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": cost_usd,
            "status": status,
            "redactions": redactions,
            "redacted_prompt": redacted_prompt,
            "response_snippet": json.dumps(output)[:500],
        }
    )
    return JSONResponse(content=response_payload)


@app.get("/metrics")
async def metrics() -> PlainTextResponse:
    return PlainTextResponse(generate_latest(REGISTRY).decode("utf-8"), media_type=CONTENT_TYPE_LATEST)


@app.get("/api/stats")
async def api_stats() -> Dict[str, Any]:
    return fetch_stats(limit=20)


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard() -> HTMLResponse:
    html_path = Path(__file__).with_name("dashboard.html")
    return HTMLResponse(html_path.read_text(encoding="utf-8"))
