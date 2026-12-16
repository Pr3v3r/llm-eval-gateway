"""Focused tests for strict output validation, bounded retries/fallback,
explicit mock mode, the Ollama provider, cost accounting and error hygiene."""

from __future__ import annotations

import importlib
import json
import re
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import validate_triage_output

VALID_OUTPUT = {
    "category": "database",
    "severity": "P2",
    "summary": "Replica lag is growing",
    "next_step": "Check replication lag",
}


async def _fast_sleep(_delay: float) -> None:
    """No-op replacement for asyncio.sleep so retry/backoff tests stay fast."""
    return None


@contextmanager
def gateway(monkeypatch, tmp_path, **env):
    """Build an isolated gateway app with explicit environment and fast retries."""
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("OTEL_CONSOLE", "0")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    import app.main as main

    importlib.reload(main)
    # main only ever uses asyncio.sleep; swap it so backoff costs no wall time.
    monkeypatch.setattr(main, "asyncio", SimpleNamespace(sleep=_fast_sleep))
    with TestClient(main.app) as client:
        yield main, client


def install_transport(monkeypatch, handler):
    """Serve all outbound httpx.AsyncClient calls from a MockTransport."""
    import app.main as main

    real_client = main.httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs.pop("timeout", None)
        return real_client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(main.httpx, "AsyncClient", factory)


def metric_value(text: str, name: str) -> float:
    match = re.search(rf"^{re.escape(name)}(?:\{{[^}}]*\}})? ([0-9.eE+-]+)$", text, re.M)
    return float(match.group(1)) if match else 0.0


def http_status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://provider.invalid/x")
    return httpx.HTTPStatusError(
        f"provider returned {status}", request=request, response=httpx.Response(status, request=request)
    )


# --------------------------------------------------------------------------- #
# 2. Strict structured output validation
# --------------------------------------------------------------------------- #


def test_validate_accepts_canonical_output():
    assert validate_triage_output(dict(VALID_OUTPUT)) == VALID_OUTPUT


def test_validate_normalizes_category_and_severity():
    out = validate_triage_output({**VALID_OUTPUT, "category": "  Network ", "severity": "p3"})
    assert out["category"] == "network"
    assert out["severity"] == "P3"


@pytest.mark.parametrize("category", ["billing", "Networks", "network,auth", "", "db"])
def test_validate_rejects_invalid_category(category):
    with pytest.raises(ValueError):
        validate_triage_output({**VALID_OUTPUT, "category": category})


@pytest.mark.parametrize("severity", ["P0", "P5", "high", "", 2, None])
def test_validate_rejects_invalid_severity(severity):
    with pytest.raises(ValueError):
        validate_triage_output({**VALID_OUTPUT, "severity": severity})


@pytest.mark.parametrize("field", ["category", "severity", "summary", "next_step"])
def test_validate_rejects_missing_required_field(field):
    payload = dict(VALID_OUTPUT)
    del payload[field]
    with pytest.raises(ValueError):
        validate_triage_output(payload)


@pytest.mark.parametrize("field", ["category", "severity", "summary", "next_step"])
def test_validate_rejects_empty_required_field(field):
    with pytest.raises(ValueError):
        validate_triage_output({**VALID_OUTPUT, field: "   "})


def test_validate_rejects_non_object_output():
    with pytest.raises(ValueError):
        validate_triage_output(["database", "P2"])
    with pytest.raises(ValueError):
        validate_triage_output(None)


def test_eval_prompt_version_states_enforced_severity_vocabulary():
    """Regression guard for the 0%-validity Ollama run.

    The eval sends prompt_version="v1", and validate_triage_output() enforces a
    P1-P4 severity for EVERY prompt version. v1 previously never told the model
    that, so models were free to answer "high"/"critical" and fail validation.
    """
    from app.main import SYSTEM_PROMPTS

    prompt = SYSTEM_PROMPTS["v1"]
    assert "severity" in prompt
    for token in ("P1", "P2", "P3", "P4"):
        assert token in prompt, f"v1 prompt does not state severity {token}"


def test_ollama_schema_matches_validation_contract():
    from app.main import (
        REQUIRED_OUTPUT_FIELDS,
        TRIAGE_OUTPUT_SCHEMA,
        VALID_CATEGORIES,
        VALID_SEVERITIES,
    )

    schema = TRIAGE_OUTPUT_SCHEMA
    assert schema["type"] == "object"
    assert set(schema["required"]) == set(REQUIRED_OUTPUT_FIELDS)
    assert set(schema["properties"]["category"]["enum"]) == set(VALID_CATEGORIES)
    assert set(schema["properties"]["severity"]["enum"]) == set(VALID_SEVERITIES)
    for field in REQUIRED_OUTPUT_FIELDS:
        assert schema["properties"][field]["type"] == "string"


def test_failed_request_reports_fallback_model_and_usage(monkeypatch, tmp_path):
    calls = []

    async def fake_mock(model, prompt, prompt_version, is_primary):
        calls.append(model)
        # both attempts return an out-of-contract severity
        return {
            "output": {**VALID_OUTPUT, "severity": "high"},
            "input_tokens": 111,
            "output_tokens": 22,
        }

    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="1",
        MOCK_FAIL_PRIMARY="0",
        PRIMARY_MODEL="primary-mock",
        FALLBACK_MODEL="fallback-mock",
    ) as (main, client):
        monkeypatch.setattr(main, "mock_generate", fake_mock)
        resp = client.post("/v1/generate", json={"input": "database outage"})

    assert resp.status_code == 502
    detail = resp.json()["detail"]
    assert detail["error"] == "invalid_model_output"
    # the failure really did go through the fallback, and the provider really
    # did consume tokens -- neither may be reported as zero
    assert detail["fallback"] is True
    assert detail["model"] == "fallback-mock"
    assert detail["input_tokens"] == 111
    assert detail["output_tokens"] == 22
    assert len(calls) == 3  # 2 primary + 1 fallback

    stats = client.get("/api/stats").json()
    assert stats["recent_requests"][0]["fallback"] is True
    assert stats["recent_requests"][0]["model"] == "fallback-mock"


def test_config_error_reports_honest_zero_usage(monkeypatch, tmp_path):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    with gateway(
        monkeypatch, tmp_path, LLM_MOCK="0", PRIMARY_MODEL="gemini-1.5-flash"
    ) as (main, client):
        resp = client.post("/v1/generate", json={"input": "database outage"})

    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert detail["error"] == "provider_not_configured"
    # no provider call happened, so zero is the truthful value
    assert detail["fallback"] is False
    assert detail["input_tokens"] == 0
    assert detail["output_tokens"] == 0


def test_safe_error_never_echoes_raw_exception_text():
    import app.main as main

    raw = "boom AIzaSySECRETSECRETSECRETSECRETSECRET1 http://user:pass@internal"
    for exc in (
        RuntimeError(raw),
        ValueError(raw),
        main.OutputValidationError(raw),
        main.ProviderConfigError(raw),
        http_status_error(503),
        httpx.ConnectTimeout(raw),
    ):
        _code, message, _status = main.safe_error(exc)
        assert "SECRET" not in message
        assert "user:pass" not in message
        assert "boom" not in message


# --------------------------------------------------------------------------- #
# 2/3. Validation failures, malformed responses -> bounded retries + fallback
# --------------------------------------------------------------------------- #


def test_invalid_category_retries_then_falls_back(monkeypatch, tmp_path):
    calls = []

    async def fake_mock(model, prompt, prompt_version, is_primary):
        calls.append(model)
        payload = {**VALID_OUTPUT, "category": "billing"} if is_primary else dict(VALID_OUTPUT)
        return {"output": payload, "input_tokens": 5, "output_tokens": 4}

    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="1",
        MOCK_FAIL_PRIMARY="0",
        PRIMARY_MODEL="primary-mock",
        FALLBACK_MODEL="fallback-mock",
    ) as (main, client):
        monkeypatch.setattr(main, "mock_generate", fake_mock)
        resp = client.post("/v1/generate", json={"input": "database outage", "prompt_version": "v1"})

    assert resp.status_code == 200
    data = resp.json()
    assert data["fallback"] is True
    assert data["model"] == "fallback-mock"
    # bounded: 2 primary attempts, then exactly 1 fallback attempt
    assert calls == ["primary-mock", "primary-mock", "fallback-mock"]


@pytest.mark.parametrize(
    "bad_field,bad_value",
    [("severity", "P9"), ("summary", None), ("next_step", "")],
)
def test_invalid_severity_and_missing_fields_fall_back(
    monkeypatch, tmp_path, bad_field, bad_value
):
    calls = []

    async def fake_mock(model, prompt, prompt_version, is_primary):
        calls.append(model)
        payload = dict(VALID_OUTPUT)
        if is_primary:
            payload[bad_field] = bad_value
        return {"output": payload, "input_tokens": 5, "output_tokens": 4}

    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="1",
        MOCK_FAIL_PRIMARY="0",
        PRIMARY_MODEL="primary-mock",
        FALLBACK_MODEL="fallback-mock",
    ) as (main, client):
        monkeypatch.setattr(main, "mock_generate", fake_mock)
        resp = client.post("/v1/generate", json={"input": "database outage"})

    assert resp.status_code == 200
    assert resp.json()["fallback"] is True
    assert calls == ["primary-mock", "primary-mock", "fallback-mock"]


def test_all_attempts_malformed_returns_safe_502(monkeypatch, tmp_path):
    calls = []

    async def fake_mock(model, prompt, prompt_version, is_primary):
        calls.append(model)
        return {"output": "definitely not a dict", "input_tokens": 1, "output_tokens": 1}

    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="1",
        MOCK_FAIL_PRIMARY="0",
        PRIMARY_MODEL="primary-mock",
        FALLBACK_MODEL="fallback-mock",
    ) as (main, client):
        monkeypatch.setattr(main, "mock_generate", fake_mock)
        resp = client.post("/v1/generate", json={"input": "database outage"})

    assert resp.status_code == 502
    detail = resp.json()["detail"]
    assert detail["error"] == "invalid_model_output"
    assert len(calls) == 3
    assert "Traceback" not in resp.text


def test_timeout_is_retried_then_falls_back(monkeypatch, tmp_path):
    calls = []

    async def fake_mock(model, prompt, prompt_version, is_primary):
        calls.append(model)
        if is_primary:
            raise httpx.ConnectTimeout("connect timed out to https://secret.internal")
        return {"output": dict(VALID_OUTPUT), "input_tokens": 3, "output_tokens": 3}

    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="1",
        MOCK_FAIL_PRIMARY="0",
        PRIMARY_MODEL="primary-mock",
        FALLBACK_MODEL="fallback-mock",
    ) as (main, client):
        monkeypatch.setattr(main, "mock_generate", fake_mock)
        resp = client.post("/v1/generate", json={"input": "network dns timeout"})

    assert resp.status_code == 200
    assert resp.json()["fallback"] is True
    assert calls == ["primary-mock", "primary-mock", "fallback-mock"]
    assert "secret.internal" not in resp.text


def test_provider_5xx_is_retried_then_falls_back(monkeypatch, tmp_path):
    calls = []

    async def fake_mock(model, prompt, prompt_version, is_primary):
        calls.append(model)
        if is_primary:
            raise http_status_error(503)
        return {"output": dict(VALID_OUTPUT), "input_tokens": 3, "output_tokens": 3}

    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="1",
        MOCK_FAIL_PRIMARY="0",
        PRIMARY_MODEL="primary-mock",
        FALLBACK_MODEL="fallback-mock",
    ) as (main, client):
        monkeypatch.setattr(main, "mock_generate", fake_mock)
        resp = client.post("/v1/generate", json={"input": "storage volume full"})

    assert resp.status_code == 200
    assert resp.json()["fallback"] is True
    assert calls == ["primary-mock", "primary-mock", "fallback-mock"]


def test_client_side_rejection_is_not_retried_or_fallbacked(monkeypatch, tmp_path):
    calls = []

    async def fake_mock(model, prompt, prompt_version, is_primary):
        calls.append(model)
        raise http_status_error(400)

    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="1",
        MOCK_FAIL_PRIMARY="0",
        PRIMARY_MODEL="primary-mock",
        FALLBACK_MODEL="fallback-mock",
    ) as (main, client):
        monkeypatch.setattr(main, "mock_generate", fake_mock)
        resp = client.post("/v1/generate", json={"input": "auth login broken"})

    assert resp.status_code == 502
    assert resp.json()["detail"]["error"] == "provider_rejected_request"
    assert calls == ["primary-mock"]


def test_non_json_provider_body_is_bounded_then_fails_safe(monkeypatch, tmp_path):
    hits = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        hits["n"] += 1
        return httpx.Response(200, text="<html>upstream proxy error</html>")

    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="0",
        GEMINI_API_KEY="fake-test-key-never-sent",
        PRIMARY_MODEL="gemini-1.5-flash",
        FALLBACK_MODEL="gemini-1.5-flash-8b",
    ) as (main, client):
        install_transport(monkeypatch, handler)
        resp = client.post("/v1/generate", json={"input": "deployment pipeline stuck"})

    assert resp.status_code == 502
    assert resp.json()["detail"]["error"] == "invalid_model_output"
    assert hits["n"] == 3  # 2 primary attempts + 1 fallback, no unbounded loop
    assert "fake-test-key-never-sent" not in resp.text
    assert "upstream proxy error" not in resp.text


# --------------------------------------------------------------------------- #
# 3/6. Fallback telemetry
# --------------------------------------------------------------------------- #


def test_fallback_metric_increments_on_successful_fallback(monkeypatch, tmp_path):
    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="1",
        MOCK_FAIL_PRIMARY="1",
        PRIMARY_MODEL="primary-mock",
        FALLBACK_MODEL="fallback-mock",
    ) as (main, client):
        resp = client.post("/v1/generate", json={"input": "network dns timeout"})
        metrics = client.get("/metrics").text

    assert resp.status_code == 200
    assert resp.json()["fallback"] is True
    assert metric_value(metrics, "llm_fallbacks_total") == 1.0


def test_fallback_metric_increments_even_when_fallback_also_fails(monkeypatch, tmp_path):
    calls = []

    async def fake_mock(model, prompt, prompt_version, is_primary):
        calls.append(model)
        raise httpx.ConnectTimeout("timed out")

    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="1",
        MOCK_FAIL_PRIMARY="0",
        PRIMARY_MODEL="primary-mock",
        FALLBACK_MODEL="fallback-mock",
    ) as (main, client):
        monkeypatch.setattr(main, "mock_generate", fake_mock)
        resp = client.post("/v1/generate", json={"input": "network dns timeout"})
        metrics = client.get("/metrics").text
        stats = client.get("/api/stats").json()

    assert resp.status_code == 504
    assert resp.json()["detail"]["error"] == "provider_timeout"
    assert len(calls) == 3
    assert metric_value(metrics, "llm_fallbacks_total") == 1.0
    # telemetry attributes the failed request to the model that was actually tried last
    assert stats["recent_requests"][0]["model"] == "fallback-mock"
    assert stats["recent_requests"][0]["fallback"] is True
    assert stats["fallback_rate"] == 1.0


def test_no_fallback_metric_when_primary_succeeds(monkeypatch, tmp_path):
    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="1",
        MOCK_FAIL_PRIMARY="0",
        PRIMARY_MODEL="primary-mock",
        FALLBACK_MODEL="fallback-mock",
    ) as (main, client):
        client.post("/v1/generate", json={"input": "database outage"})
        metrics = client.get("/metrics").text

    assert metric_value(metrics, "llm_fallbacks_total") == 0.0


# --------------------------------------------------------------------------- #
# 5. Explicit mock mode
# --------------------------------------------------------------------------- #


def test_missing_credentials_never_silently_selects_mock(monkeypatch, tmp_path):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    with gateway(
        monkeypatch, tmp_path, LLM_MOCK="0", PRIMARY_MODEL="gemini-1.5-flash"
    ) as (main, client):
        assert main.is_mock_mode() is False
        resp = client.post("/v1/generate", json={"input": "database outage"})

    assert resp.status_code == 503
    payload = resp.json()
    assert payload["detail"]["error"] == "provider_not_configured"
    assert "GEMINI_API_KEY" in payload["detail"]["message"]
    assert "LLM_MOCK=1" in payload["detail"]["message"]
    # no mock output was served
    assert "output" not in payload


def test_mock_mode_requires_explicit_flag(monkeypatch, tmp_path):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    with gateway(
        monkeypatch, tmp_path, LLM_MOCK="1", PRIMARY_MODEL="primary-mock"
    ) as (main, client):
        assert main.is_mock_mode() is True
        resp = client.post("/v1/generate", json={"input": "database outage"})

    assert resp.status_code == 200
    assert resp.json()["mode"] == "mock"


def test_live_mode_reports_mode_field(monkeypatch, tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": json.dumps(VALID_OUTPUT)}]}}],
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
            },
        )

    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="0",
        GEMINI_API_KEY="fake-key",
        PRIMARY_MODEL="gemini-1.5-flash",
    ) as (main, client):
        install_transport(monkeypatch, handler)
        resp = client.post("/v1/generate", json={"input": "database outage"})

    assert resp.status_code == 200
    assert resp.json()["mode"] == "live"


# --------------------------------------------------------------------------- #
# 4. Minimal Ollama provider
# --------------------------------------------------------------------------- #


def test_ollama_model_prefix_routes_without_gemini_key(monkeypatch, tmp_path):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "message": {"role": "assistant", "content": json.dumps(VALID_OUTPUT)},
                "prompt_eval_count": 11,
                "eval_count": 7,
            },
        )

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="0",
        PRIMARY_MODEL="ollama:llama3.2",
        OLLAMA_URL="http://ollama.local:11434",
    ) as (main, client):
        install_transport(monkeypatch, handler)
        resp = client.post("/v1/generate", json={"input": "database replica lag"})

    assert resp.status_code == 200
    data = resp.json()
    assert data["model"] == "ollama:llama3.2"
    assert data["mode"] == "live"
    assert data["output"] == VALID_OUTPUT
    # local inference is not a paid API call
    assert data["cost_usd"] == 0.0
    assert seen["url"] == "http://ollama.local:11434/api/chat"
    assert seen["body"]["model"] == "llama3.2"
    # structured-output schema (not the generic "json" mode) so the decoder
    # cannot emit a value outside the strict validation contract
    fmt = seen["body"]["format"]
    assert isinstance(fmt, dict)
    assert set(fmt["required"]) == {"category", "severity", "summary", "next_step"}
    assert fmt["properties"]["severity"]["enum"] == ["P1", "P2", "P3", "P4"]
    # reasoning disabled for deterministic structured output
    assert seen["body"]["think"] is False
    # never pull/download a model
    assert "pull" not in seen["path"]


def test_ollama_empty_prefix_uses_ollama_model_env(monkeypatch, tmp_path):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "message": {"role": "assistant", "content": json.dumps(VALID_OUTPUT)},
                "prompt_eval_count": 4,
                "eval_count": 6,
            },
        )

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="0",
        PRIMARY_MODEL="ollama:",
        OLLAMA_MODEL="mistral",
        OLLAMA_URL="http://127.0.0.1:11434",
    ) as (main, client):
        install_transport(monkeypatch, handler)
        resp = client.post("/v1/generate", json={"input": "auth token rejected"})

    assert resp.status_code == 200
    assert seen["body"]["model"] == "mistral"


def test_ollama_missing_model_is_a_clear_config_error(monkeypatch, tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "model 'nope' not found"})

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="0",
        PRIMARY_MODEL="ollama:nope",
        OLLAMA_URL="http://ollama.local:11434",
    ) as (main, client):
        install_transport(monkeypatch, handler)
        resp = client.post("/v1/generate", json={"input": "database outage"})

    assert resp.status_code == 503
    assert resp.json()["detail"]["error"] == "provider_not_configured"


def test_missing_primary_model_falls_back_exactly_once(monkeypatch, tmp_path):
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        attempts.append(model)
        if model == "nope":
            return httpx.Response(404, json={"error": "model 'nope' not found"})
        return httpx.Response(
            200,
            json={
                "message": {"role": "assistant", "content": json.dumps(VALID_OUTPUT)},
                "prompt_eval_count": 4,
                "eval_count": 6,
            },
        )

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="0",
        PRIMARY_MODEL="ollama:nope",
        FALLBACK_MODEL="ollama:qwen3:14b",
        OLLAMA_URL="http://ollama.local:11434",
    ) as (main, client):
        install_transport(monkeypatch, handler)
        resp = client.post("/v1/generate", json={"input": "database outage"})
        metrics = client.get("/metrics").text

    assert resp.status_code == 200
    data = resp.json()
    assert data["fallback"] is True
    assert data["model"] == "ollama:qwen3:14b"
    assert data["output"] == VALID_OUTPUT
    # a missing model is never retried: exactly one primary then one fallback
    assert attempts == ["nope", "qwen3:14b"]
    assert metric_value(metrics, "llm_fallbacks_total") == 1.0


def test_missing_primary_model_with_missing_fallback_stays_a_safe_error(
    monkeypatch, tmp_path
):
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        attempts.append(model)
        return httpx.Response(404, json={"error": f"model '{model}' not found"})

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="0",
        PRIMARY_MODEL="ollama:nope",
        FALLBACK_MODEL="ollama:qwen3:14b",
        OLLAMA_URL="http://ollama.local:11434",
    ) as (main, client):
        install_transport(monkeypatch, handler)
        resp = client.post("/v1/generate", json={"input": "database outage"})
        metrics = client.get("/metrics").text

    detail = resp.json()["detail"]
    assert resp.status_code == 503
    assert detail["error"] == "provider_not_configured"
    # still the existing sanitized message: raw provider text is never echoed
    assert "nope" not in detail["message"]
    assert attempts == ["nope", "qwen3:14b"]
    assert detail["fallback"] is True
    assert metric_value(metrics, "llm_fallbacks_total") == 1.0


# --------------------------------------------------------------------------- #
# 6. Cost accounting
# --------------------------------------------------------------------------- #


def test_mock_mode_reports_and_records_zero_cost(monkeypatch, tmp_path):
    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="1",
        MOCK_FAIL_PRIMARY="0",
        PRIMARY_MODEL="primary-mock",
        FALLBACK_MODEL="fallback-mock",
    ) as (main, client):
        resp = client.post("/v1/generate", json={"input": "database outage"})
        metrics = client.get("/metrics").text
        stats = client.get("/api/stats").json()

    assert resp.status_code == 200
    assert resp.json()["cost_usd"] == 0.0
    assert metric_value(metrics, "llm_cost_usd_total") == 0.0
    assert stats["total_cost_usd"] == 0.0


def test_gemini_cost_matches_price_table(monkeypatch, tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": json.dumps(VALID_OUTPUT)}]}}],
                "usageMetadata": {"promptTokenCount": 1_000_000, "candidatesTokenCount": 1_000_000},
            },
        )

    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="0",
        GEMINI_API_KEY="fake-key",
        PRIMARY_MODEL="gemini-1.5-flash",
    ) as (main, client):
        install_transport(monkeypatch, handler)
        resp = client.post("/v1/generate", json={"input": "database outage"})
        metrics = client.get("/metrics").text

    # gemini-1.5-flash: 0.075 in + 0.30 out per 1M tokens
    assert resp.json()["cost_usd"] == pytest.approx(0.375, rel=1e-6)
    assert metric_value(metrics, "llm_cost_usd_total") == pytest.approx(0.375, rel=1e-6)


def test_ollama_cost_is_zero_in_metrics(monkeypatch, tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "message": {"role": "assistant", "content": json.dumps(VALID_OUTPUT)},
                "prompt_eval_count": 1000,
                "eval_count": 1000,
            },
        )

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="0",
        PRIMARY_MODEL="ollama:llama3.2",
        OLLAMA_URL="http://ollama.local:11434",
    ) as (main, client):
        install_transport(monkeypatch, handler)
        resp = client.post("/v1/generate", json={"input": "database outage"})
        metrics = client.get("/metrics").text

    assert resp.json()["cost_usd"] == 0.0
    assert metric_value(metrics, "llm_cost_usd_total") == 0.0


# --------------------------------------------------------------------------- #
# 7. No raw provider exceptions / secrets in responses or logs
# --------------------------------------------------------------------------- #


def test_raw_provider_exception_does_not_leak(monkeypatch, tmp_path):
    secret = "AIza" + "Q" * 35
    prompt_with_secret = f"contact oncall about {secret} outage"

    async def fake_mock(model, prompt, prompt_version, is_primary):
        raise RuntimeError(f"upstream exploded: {secret} for prompt {prompt}")

    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="1",
        MOCK_FAIL_PRIMARY="0",
        PRIMARY_MODEL="primary-mock",
        FALLBACK_MODEL="fallback-mock",
    ) as (main, client):
        monkeypatch.setattr(main, "mock_generate", fake_mock)
        resp = client.post("/v1/generate", json={"input": prompt_with_secret})
        stats_blob = json.dumps(client.get("/api/stats").json())
        metrics_blob = client.get("/metrics").text

    assert resp.status_code == 502
    detail = resp.json()["detail"]
    assert detail["error"] == "generation_failed"

    for blob in (resp.text, stats_blob, metrics_blob):
        assert secret not in blob
        assert "upstream exploded" not in blob
        assert "Traceback" not in blob

    # stored snippet carries only the safe code, never the raw exception
    assert "generation_failed" in stats_blob
    assert "RuntimeError" in stats_blob


def test_pii_in_prompt_is_never_stored_or_echoed(monkeypatch, tmp_path):
    with gateway(
        monkeypatch,
        tmp_path,
        LLM_MOCK="1",
        MOCK_FAIL_PRIMARY="0",
        PRIMARY_MODEL="primary-mock",
        FALLBACK_MODEL="fallback-mock",
    ) as (main, client):
        resp = client.post(
            "/v1/generate",
            json={"input": "user admin@example.com cannot login to database"},
        )
        stats_blob = json.dumps(client.get("/api/stats").json())

    assert resp.status_code == 200
    assert "admin@example.com" not in resp.text
    assert "admin@example.com" not in stats_blob
