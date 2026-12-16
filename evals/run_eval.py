"""Run evaluation suite against the gateway in-process."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from statistics import quantiles
from typing import Any, Dict, List

# Ensure project root on path when run as script
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

DATASET_PATH = Path(__file__).with_name("dataset.jsonl")


def load_dataset() -> List[Dict[str, Any]]:
    cases = []
    with DATASET_PATH.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                cases.append(json.loads(line))
    return cases


def p95(values: List[float]) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return float(values[0])
    # statistics.quantiles with n=20 gives 5th..95th percentiles; index 18 is 95th
    return float(quantiles(values, n=20)[18])


def main() -> int:
    # Mock mode must be explicit: only LLM_MOCK=1 enables it. Never infer mock
    # from missing credentials -- a missing key while live is a configuration
    # error, not a silent downgrade to the mock classifier.
    if os.getenv("LLM_MOCK", "").strip() == "":
        os.environ["LLM_MOCK"] = "0"
        print("LLM_MOCK not set -> running live (set LLM_MOCK=1 for the mock eval).")
    os.environ.setdefault("MOCK_FAIL_PRIMARY", "0")
    os.environ.setdefault("OTEL_CONSOLE", "0")
    sla_ms = float(os.getenv("LATENCY_SLA_MS", "8000"))
    # Eval mode/model are fixed for the whole run and recorded in every row.
    mode = "mock" if os.getenv("LLM_MOCK", "0") == "1" else "live"
    default_model = os.getenv("PRIMARY_MODEL", "gemini-1.5-flash")

    # Use temp SQLite DB for eval
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        db_path = tmp.name
    os.environ["DB_PATH"] = db_path

    try:
        # Import after env setup
        from app.main import app  # noqa: WPS433

        client = TestClient(app)
        cases = load_dataset()

        rows = []
        valid_json_count = 0
        correct_category = 0
        latencies: List[float] = []

        for case in cases:
            start = time.perf_counter()
            resp = client.post("/v1/generate", json={"input": case["input"], "prompt_version": "v1"})
            latency_ms = (time.perf_counter() - start) * 1000
            latencies.append(latency_ms)

            ok_json = False
            cat_ok = False
            summary_ok = False
            next_ok = False
            category = ""
            error = ""
            model_used = default_model
            input_tokens = 0
            output_tokens = 0
            fallback = False
            if resp.status_code == 200:
                data = resp.json()
                model_used = str(data.get("model") or default_model)
                input_tokens = int(data.get("input_tokens", 0) or 0)
                output_tokens = int(data.get("output_tokens", 0) or 0)
                fallback = bool(data.get("fallback", False))
                out = data.get("output")
                if isinstance(out, dict):
                    keys = {"category", "severity", "summary", "next_step"}
                    if keys.issubset(out.keys()):
                        ok_json = True
                        category = str(out.get("category", ""))
                        cat_ok = category == case["expected_category"]
                        summary_ok = bool(str(out.get("summary", "")).strip())
                        next_ok = bool(str(out.get("next_step", "")).strip())
                if not ok_json:
                    error = "invalid_json"
            else:
                # Prefer the safe structured error payload over the raw status,
                # and recover the telemetry the gateway reports for failures.
                payload = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else None
                detail = payload.get("detail") if isinstance(payload, dict) else None
                if isinstance(detail, dict):
                    error = str(detail.get("error") or f"http_{resp.status_code}")
                    model_used = str(detail.get("model") or model_used)
                    input_tokens = int(detail.get("input_tokens", 0) or 0)
                    output_tokens = int(detail.get("output_tokens", 0) or 0)
                    fallback = bool(detail.get("fallback", False))
                else:
                    error = f"http_{resp.status_code}"

            if ok_json and summary_ok and next_ok:
                valid_json_count += 1
            if cat_ok:
                correct_category += 1

            rows.append(
                {
                    "id": case["id"],
                    "expected_category": case["expected_category"],
                    "predicted_category": category,
                    "schema_valid": ok_json and summary_ok and next_ok,
                    "category_correct": cat_ok,
                    "model": model_used,
                    "mode": mode,
                    "latency_ms": round(latency_ms, 2),
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "fallback": fallback,
                    "error": error,
                }
            )

        total = len(cases)
        json_validity = (valid_json_count / total) if total else 0.0
        category_accuracy = (correct_category / total) if total else 0.0
        p95_latency = p95(latencies)

        # Print results table
        header = (
            f"{'ID':<8} {'EXP':<12} {'GOT':<12} {'SCHEMA':<7} {'CAT':<5} "
            f"{'LAT(ms)':<10} {'TOK(in/out)':<13} {'FALLBACK':<9} {'ERR'}"
        )
        print(header)
        print("-" * len(header))
        for r in rows:
            print(
                f"{r['id']:<8} {r['expected_category']:<12} {r['predicted_category']:<12} "
                f"{str(r['schema_valid']):<7} {str(r['category_correct']):<5} "
                f"{r['latency_ms']:<10} {str(r['input_tokens']) + '/' + str(r['output_tokens']):<13} "
                f"{str(r['fallback']):<9} {r['error']}"
            )
        print("-" * len(header))
        print(f"Cases: {total}")
        print(f"Model: {default_model}")
        print(f"Mode: {mode}")
        print(f"JSON validity: {json_validity*100:.1f}% ({valid_json_count}/{total})")
        print(f"Category accuracy: {category_accuracy*100:.1f}% ({correct_category}/{total})")
        print(f"p95 latency: {p95_latency:.2f} ms (SLA {sla_ms} ms)")
        print(
            f"Tokens: {sum(r['input_tokens'] for r in rows)} in / "
            f"{sum(r['output_tokens'] for r in rows)} out"
        )
        print(f"Fallback requests: {sum(1 for r in rows if r['fallback'])}/{total}")

        passed = (
            json_validity >= 1.0
            and category_accuracy >= 0.85
            and p95_latency <= sla_ms
        )
        print("RESULT:", "PASS" if passed else "FAIL")

        if not passed and rows and all(r["error"] == "provider_not_configured" for r in rows):
            print(
                "Hint: the selected live provider is not configured. Set GEMINI_API_KEY "
                "for Gemini, point PRIMARY_MODEL at 'ollama:<model>' for local Ollama, "
                "or set LLM_MOCK=1 to run the mock eval."
            )

        results = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "model": default_model,
            "mode": mode,
            "total": total,
            "json_validity": json_validity,
            "category_accuracy": category_accuracy,
            "p95_latency_ms": p95_latency,
            "total_input_tokens": sum(r["input_tokens"] for r in rows),
            "total_output_tokens": sum(r["output_tokens"] for r in rows),
            "fallback_requests": sum(1 for r in rows if r["fallback"]),
            "passed": passed,
            "rows": rows,
        }
        # Preserve every run: one timestamped file per run, never overwrite.
        out_dir = ROOT / "evals" / "results"
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        safe_model = re.sub(r"[^A-Za-z0-9._-]+", "-", default_model).strip("-") or "model"
        out_path = out_dir / f"results_{stamp}_{safe_model}_{mode}.json"
        suffix = 1
        while out_path.exists():
            suffix += 1
            out_path = out_dir / f"results_{stamp}_{safe_model}_{mode}-{suffix}.json"
        out_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
        print(f"Wrote results to {out_path}")

        return 0 if passed else 1
    finally:
        try:
            os.remove(db_path)
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
