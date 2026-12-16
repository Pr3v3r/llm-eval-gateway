"""Tests for the eval runner: timestamped result files and recorded fields."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest


@pytest.fixture()
def eval_env(tmp_path, monkeypatch):
    """Run evals/run_eval.py against a temp output dir and temp DB, in mock mode."""
    import evals.run_eval as run_eval

    monkeypatch.setattr(run_eval, "ROOT", tmp_path)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "unused.db"))
    monkeypatch.setenv("LLM_MOCK", "1")
    monkeypatch.setenv("MOCK_FAIL_PRIMARY", "0")
    monkeypatch.setenv("PRIMARY_MODEL", "primary-mock")
    monkeypatch.setenv("FALLBACK_MODEL", "fallback-mock")
    monkeypatch.setenv("OTEL_CONSOLE", "0")
    monkeypatch.setenv("LATENCY_SLA_MS", "8000")
    # keep retry backoff instant
    import app.main as main

    monkeypatch.setattr(main, "asyncio", SimpleNamespace(sleep=_fast_sleep))
    return run_eval


async def _fast_sleep(_delay: float) -> None:
    return None


def _write_outputs(capsys, eval_env):
    """Execute the runner and return (exit_code, printed_output, result_files)."""
    code = eval_env.main()
    printed = capsys.readouterr().out
    results_dir = eval_env.ROOT / "evals" / "results"
    files = sorted(results_dir.glob("results_*.json")) if results_dir.exists() else []
    return code, printed, files


def test_eval_writes_timestamped_file_and_never_results_json(capsys, eval_env):
    code, printed, files = _write_outputs(capsys, eval_env)

    assert code == 0, printed
    assert len(files) == 1
    # never overwrites the legacy rolling file
    assert not (eval_env.ROOT / "evals" / "results.json").exists()

    name = files[0].name
    assert name.startswith("results_")
    assert name.endswith("_primary-mock_mock.json")
    # timestamp is embedded and filename-safe (no colons, for Windows)
    stamp = name[len("results_"):].split("_", 1)[0]
    assert len(stamp) == len("20261216T120000Z")
    assert stamp.endswith("Z")
    assert ":" not in name


def test_eval_records_required_fields_per_request(capsys, eval_env):
    code, printed, files = _write_outputs(capsys, eval_env)

    assert code == 0, printed
    payload = json.loads(files[0].read_text(encoding="utf-8"))
    rows = payload["rows"]
    assert len(rows) == 20

    required = {
        "model",
        "mode",
        "latency_ms",
        "input_tokens",
        "output_tokens",
        "expected_category",
        "predicted_category",
        "schema_valid",
        "fallback",
    }
    for row in rows:
        assert required.issubset(row.keys())
        assert row["model"] == "primary-mock"
        assert row["mode"] == "mock"
        assert isinstance(row["latency_ms"], (int, float)) and row["latency_ms"] >= 0
        assert isinstance(row["input_tokens"], int) and row["input_tokens"] > 0
        assert isinstance(row["output_tokens"], int) and row["output_tokens"] > 0
        assert row["expected_category"] in {
            "network", "database", "storage", "auth",
            "deployment", "application", "security", "capacity",
        }
        assert isinstance(row["schema_valid"], bool)
        assert isinstance(row["fallback"], bool)
        assert row["fallback"] is False
        assert row["error"] == ""

    assert payload["model"] == "primary-mock"
    assert payload["mode"] == "mock"
    assert payload["total_input_tokens"] > 0
    assert payload["total_output_tokens"] > 0
    assert payload["fallback_requests"] == 0
    assert payload["passed"] is True


def test_eval_keeps_separate_files_for_back_to_back_runs(capsys, eval_env):
    _, _, first = _write_outputs(capsys, eval_env)
    first_names = {f.name for f in first}
    _, _, after = _write_outputs(capsys, eval_env)
    after_names = {f.name for f in after}

    # a new timestamped file appears (or a -2 suffix within the same second)
    # and the earlier run is preserved rather than overwritten
    assert len(first_names) == 1
    assert len(after_names) == 2
    assert first_names.issubset(after_names)
    assert len(after_names - first_names) == 1


def test_eval_records_fallback_and_tokens_when_primary_fails(capsys, eval_env, monkeypatch):
    monkeypatch.setenv("MOCK_FAIL_PRIMARY", "1")
    monkeypatch.setenv("PRIMARY_MODEL", "primary-mock")
    monkeypatch.setenv("FALLBACK_MODEL", "fallback-mock")

    code, printed, files = _write_outputs(capsys, eval_env)

    assert code == 0, printed
    payload = json.loads(files[0].read_text(encoding="utf-8"))
    assert payload["fallback_requests"] == 20
    for row in payload["rows"]:
        assert row["fallback"] is True
        assert row["model"] == "fallback-mock"
