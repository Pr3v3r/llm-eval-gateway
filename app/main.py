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
        "category must be one of: network, database, storage, auth, deployment, application, security, capacity."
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


def estimate_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    inp_rate, out_rate = PRICE_TABLE_USD_PER_MILLION.get(
        model, PRICE_TABLE_USD_PER_MILLION["default"]
    )
    return (input_tokens / 1_000_000) * inp_rate + (output_tokens / 1_000_000) * out_rate


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default)


def is_mock_mode() -> bool:
    return _env("LLM_MOCK", "0") == "1" or not _env("GEMINI_API_KEY", "").strip()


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
    return {"output": output, "input_tokens": input_tokens, "output_tokens": output_tokens}


async def gemini_generate(model: str, prompt: str, system_prompt: str) -> Dict[str, Any]:
    api_key = _env("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("missing GEMINI_API_KEY")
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
    data = resp.json()
    text = (
        data.get("candidates", [{}])[0]
        .get("content", {})
        .get("parts", [{}])[0]
        .get("text", "")
    )
    try:
        output = json.loads(text)
    except Exception:
        # try to extract JSON object
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if not m:
            raise ValueError("Model did not return valid JSON")
        output = json.loads(m.group(0))
    usage = data.get("usageMetadata", {}) or {}
    input_tokens = int(usage.get("promptTokenCount", 0) or 0)
    output_tokens = int(usage.get("candidatesTokenCount", 0) or 0)
    return {"output": output, "input_tokens": input_tokens, "output_tokens": output_tokens}


def _is_retryable(exc: Exception) -> bool:
    if isinstance(exc, (httpx.TimeoutException, httpx.ConnectError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code if exc.response is not None else 0
        return code == 429 or code >= 500
    if isinstance(exc, RuntimeError) and "mock primary failure" in str(exc):
        return True
    return False


async def call_model(model: str, prompt: str, prompt_version: str, is_primary: bool) -> Dict[str, Any]:
    mock = is_mock_mode()
    system_prompt = SYSTEM_PROMPTS[prompt_version]
    if mock:
        return await mock_generate(model, prompt, prompt_version, is_primary)
    return await gemini_generate(model, prompt, system_prompt)


async def resilient_generate(
    redacted_prompt: str, prompt_version: str
) -> Tuple[Dict[str, Any], str, bool]:
    primary = _env("PRIMARY_MODEL", "gemini-1.5-flash")
    fallback_model = _env("FALLBACK_MODEL", "gemini-1.5-flash-8b")

    # Primary: 2 attempts with exponential backoff
    last_exc: Optional[Exception] = None
    for attempt in range(2):
        try:
            with tracer.start_as_current_span("model_call") as span:
                span.set_attribute("model", primary)
                span.set_attribute("prompt_version", prompt_version)
                span.set_attribute("fallback", False)
                result = await call_model(primary, redacted_prompt, prompt_version, is_primary=True)
                span.set_attribute("input_tokens", result.get("input_tokens", 0))
                span.set_attribute("output_tokens", result.get("output_tokens", 0))
            return result, primary, False
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if not _is_retryable(exc) or attempt == 1:
                break
            await asyncio.sleep(0.2 * (2 ** attempt))

    # Fallback: once on retryable failures
    if last_exc is not None and _is_retryable(last_exc):
        with tracer.start_as_current_span("model_call") as span:
            span.set_attribute("model", fallback_model)
            span.set_attribute("prompt_version", prompt_version)
            span.set_attribute("fallback", True)
            result = await call_model(fallback_model, redacted_prompt, prompt_version, is_primary=False)
            span.set_attribute("input_tokens", result.get("input_tokens", 0))
            span.set_attribute("output_tokens", result.get("output_tokens", 0))
        return result, fallback_model, True

    assert last_exc is not None
    raise last_exc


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
    try:
        with tracer.start_as_current_span("generate_request") as span:
            span.set_attribute("prompt_version", prompt_version)
            result, model_used, fallback = await resilient_generate(redacted_prompt, prompt_version)
            output = result.get("output", {})
            input_tokens = int(result.get("input_tokens", 0) or 0)
            output_tokens = int(result.get("output_tokens", 0) or 0)
            span.set_attribute("model", model_used)
            span.set_attribute("fallback", fallback)
            span.set_attribute("tokens", input_tokens + output_tokens)
    except Exception as exc:  # noqa: BLE001
        status = "error"
        latency_ms = (time.perf_counter() - start) * 1000
        REQUESTS_TOTAL.labels(model=model_used, status=status).inc()
        LATENCY_SECONDS.observe(latency_ms / 1000)
        if fallback:
            FALLBACKS_TOTAL.inc()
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
                "response_snippet": str(exc),
            }
        )
        raise HTTPException(status_code=502, detail=f"Generation failed: {exc}")

    latency_ms = (time.perf_counter() - start) * 1000
    cost_usd = estimate_cost_usd(model_used, input_tokens, output_tokens)

    REQUESTS_TOTAL.labels(model=model_used, status=status).inc()
    LATENCY_SECONDS.observe(latency_ms / 1000)
    TOKENS_TOTAL.labels(direction="input").inc(input_tokens)
    TOKENS_TOTAL.labels(direction="output").inc(output_tokens)
    COST_USD_TOTAL.inc(cost_usd)
    if fallback:
        FALLBACKS_TOTAL.inc()

    response_payload = {
        "output": output,
        "model": model_used,
        "fallback": fallback,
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
