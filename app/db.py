"""SQLite persistence for request telemetry."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List


def get_db_path() -> str:
    """Read DB path at call time so tests can override it."""
    return os.getenv("DB_PATH", "gateway.db")


def init_db() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                prompt_version TEXT NOT NULL,
                model TEXT NOT NULL,
                fallback INTEGER NOT NULL,
                latency_ms REAL NOT NULL,
                input_tokens INTEGER NOT NULL,
                output_tokens INTEGER NOT NULL,
                cost_usd REAL NOT NULL,
                status TEXT NOT NULL,
                redactions TEXT NOT NULL,
                redacted_prompt TEXT NOT NULL,
                response_snippet TEXT NOT NULL
            )
            """
        )
        conn.commit()


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(get_db_path(), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def log_request(record: Dict[str, Any]) -> None:
    init_db()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO requests (
                ts, prompt_version, model, fallback, latency_ms,
                input_tokens, output_tokens, cost_usd, status, redactions,
                redacted_prompt, response_snippet
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["ts"],
                record["prompt_version"],
                record["model"],
                1 if record.get("fallback") else 0,
                float(record["latency_ms"]),
                int(record["input_tokens"]),
                int(record["output_tokens"]),
                float(record["cost_usd"]),
                record["status"],
                json.dumps(record.get("redactions", {})),
                record.get("redacted_prompt", ""),
                record.get("response_snippet", "")[:500],
            ),
        )
        conn.commit()


def fetch_stats(limit: int = 20) -> Dict[str, Any]:
    init_db()
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM requests ORDER BY id DESC").fetchall()
        total = len(rows)
        latencies = [r["latency_ms"] for r in rows]
        cost_total = sum(r["cost_usd"] for r in rows)
        fallback_count = sum(1 for r in rows if r["fallback"])

        def percentile(values: List[float], p: float) -> float:
            if not values:
                return 0.0
            s = sorted(values)
            k = (len(s) - 1) * p
            f = int(k)
            c = min(f + 1, len(s) - 1)
            if f == c:
                return float(s[f])
            return float(s[f] + (k - f) * (s[c] - s[f]))

        by_version: Dict[str, Dict[str, float]] = {}
        for r in rows:
            v = r["prompt_version"]
            by_version.setdefault(v, {"count": 0, "cost": 0.0, "latency_sum": 0.0})
            by_version[v]["count"] += 1
            by_version[v]["cost"] += r["cost_usd"]
            by_version[v]["latency_sum"] += r["latency_ms"]
        per_version = {
            v: {
                "count": d["count"],
                "cost_usd": round(d["cost"], 8),
                "avg_latency_ms": round(d["latency_sum"] / d["count"], 2) if d["count"] else 0.0,
            }
            for v, d in by_version.items()
        }

        guardrail_by_type: Dict[str, int] = {}
        for r in rows:
            try:
                reds = json.loads(r["redactions"] or "{}")
            except Exception:
                reds = {}
            for t, n in reds.items():
                guardrail_by_type[t] = guardrail_by_type.get(t, 0) + int(n)

        recent = [
            {
                "ts": r["ts"],
                "prompt_version": r["prompt_version"],
                "model": r["model"],
                "fallback": bool(r["fallback"]),
                "latency_ms": r["latency_ms"],
                "cost_usd": r["cost_usd"],
                "status": r["status"],
                "redactions": json.loads(r["redactions"] or "{}"),
                "redacted_prompt": r["redacted_prompt"],
                "response_snippet": r["response_snippet"],
            }
            for r in rows[:limit]
        ]

        return {
            "total_requests": total,
            "p50_latency_ms": round(percentile(latencies, 0.5), 2),
            "p95_latency_ms": round(percentile(latencies, 0.95), 2),
            "total_cost_usd": round(cost_total, 8),
            "cost_per_prompt_version": {v: d["cost_usd"] for v, d in per_version.items()},
            "avg_latency_per_prompt_version": {v: d["avg_latency_ms"] for v, d in per_version.items()},
            "fallback_rate": round(fallback_count / total, 4) if total else 0.0,
            "guardrail_triggers_by_type": guardrail_by_type,
            "recent_requests": recent,
        }
