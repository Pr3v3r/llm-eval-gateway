"""Run evaluation suite against the gateway in-process."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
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
    os.environ.setdefault("LLM_MOCK", "1")
    os.environ.setdefault("MOCK_FAIL_PRIMARY", "0")
    os.environ.setdefault("OTEL_CONSOLE", "0")
    sla_ms = float(os.getenv("LATENCY_SLA_MS", "8000"))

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
            if resp.status_code == 200:
                data = resp.json()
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
                error = f"http_{resp.status_code}"

            if ok_json and summary_ok and next_ok:
                valid_json_count += 1
            if cat_ok:
                correct_category += 1

            rows.append(
                {
                    "id": case["id"],
                    "expected": case["expected_category"],
                    "got": category,
                    "valid": ok_json and summary_ok and next_ok,
                    "cat_ok": cat_ok,
                    "latency_ms": round(latency_ms, 2),
                    "error": error,
                }
            )

        total = len(cases)
        json_validity = (valid_json_count / total) if total else 0.0
        category_accuracy = (correct_category / total) if total else 0.0
        p95_latency = p95(latencies)

        # Print results table
        header = f"{'ID':<8} {'EXP':<12} {'GOT':<12} {'VALID':<7} {'CAT':<5} {'LAT(ms)':<10} {'ERR'}"
        print(header)
        print("-" * len(header))
        for r in rows:
            print(
                f"{r['id']:<8} {r['expected']:<12} {r['got']:<12} "
                f"{str(r['valid']):<7} {str(r['cat_ok']):<5} {r['latency_ms']:<10} {r['error']}"
            )
        print("-" * len(header))
        print(f"Cases: {total}")
        print(f"JSON validity: {json_validity*100:.1f}% ({valid_json_count}/{total})")
        print(f"Category accuracy: {category_accuracy*100:.1f}% ({correct_category}/{total})")
        print(f"p95 latency: {p95_latency:.2f} ms (SLA {sla_ms} ms)")

        passed = (
            json_validity >= 1.0
            and category_accuracy >= 0.85
            and p95_latency <= sla_ms
        )
        print("RESULT:", "PASS" if passed else "FAIL")

        results = {
            "total": total,
            "json_validity": json_validity,
            "category_accuracy": category_accuracy,
            "p95_latency_ms": p95_latency,
            "passed": passed,
            "rows": rows,
        }
        out_path = ROOT / "evals" / "results.json"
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
