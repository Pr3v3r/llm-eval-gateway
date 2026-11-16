import importlib
import os

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("LLM_MOCK", "1")
    monkeypatch.setenv("MOCK_FAIL_PRIMARY", "0")
    monkeypatch.setenv("PRIMARY_MODEL", "primary-mock")
    monkeypatch.setenv("FALLBACK_MODEL", "fallback-mock")
    monkeypatch.setenv("OTEL_CONSOLE", "0")

    import app.main as main

    importlib.reload(main)
    with TestClient(main.app) as c:
        yield c


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_happy_path_generate(client):
    payload = {"input": "Application API returns 500 errors and service crash", "prompt_version": "v1"}
    r = client.post("/v1/generate", json=payload)
    assert r.status_code == 200
    data = r.json()
    assert set(data["output"].keys()) == {"category", "severity", "summary", "next_step"}
    assert data["model"] == "primary-mock"
    assert data["fallback"] is False
    assert "latency_ms" in data and "cost_usd" in data
    assert data["output"]["category"] == "application"


def test_guardrail_hit(client):
    payload = {"input": "Contact admin@example.com about database outage", "prompt_version": "v1"}
    r = client.post("/v1/generate", json=payload)
    assert r.status_code == 200
    data = r.json()
    assert "EMAIL" in data["redactions"]
    # ensure stored/recent prompt is redacted
    stats = client.get("/api/stats").json()
    assert stats["recent_requests"]
    assert "admin@example.com" not in stats["recent_requests"][0]["redacted_prompt"]
    assert "[REDACTED_EMAIL]" in stats["recent_requests"][0]["redacted_prompt"]


def test_fallback_path(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("LLM_MOCK", "1")
    monkeypatch.setenv("MOCK_FAIL_PRIMARY", "1")
    monkeypatch.setenv("PRIMARY_MODEL", "primary-mock")
    monkeypatch.setenv("FALLBACK_MODEL", "fallback-mock")
    monkeypatch.setenv("OTEL_CONSOLE", "0")

    import app.main as main

    importlib.reload(main)
    with TestClient(main.app) as c:
        r = c.post("/v1/generate", json={"input": "Network DNS timeout issue", "prompt_version": "v1"})
        assert r.status_code == 200
        data = r.json()
        assert data["fallback"] is True
        assert data["model"] == "fallback-mock"


def test_invalid_prompt_version(client):
    r = client.post("/v1/generate", json={"input": "something", "prompt_version": "v9"})
    assert r.status_code == 400


def test_metrics_output(client):
    # generate one request so counters exist
    client.post("/v1/generate", json={"input": "storage disk full", "prompt_version": "v1"})
    r = client.get("/metrics")
    assert r.status_code == 200
    body = r.text
    assert "llm_requests_total" in body
    assert "llm_latency_seconds" in body
    assert "llm_tokens_total" in body
    assert "llm_cost_usd_total" in body
    assert "llm_fallbacks_total" in body
    assert "llm_guardrail_triggers_total" in body
