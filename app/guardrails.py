"""Input guardrails: redact sensitive data before model calls/storage."""

from __future__ import annotations

import re
from typing import Dict, Tuple

# Patterns and their redaction labels. Order matters (more specific first).
_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    ("EMAIL", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[REDACTED_EMAIL]"),
    ("API_KEY_GOOGLE", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "[REDACTED_API_KEY]"),
    ("API_KEY_OPENAI", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"), "[REDACTED_API_KEY]"),
    ("API_KEY_GITHUB", re.compile(r"\bghp_[A-Za-z0-9]{36}\b"), "[REDACTED_API_KEY]"),
    ("API_KEY_AWS", re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_API_KEY]"),
    ("SSN", re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[REDACTED_SSN]"),
    ("AADHAAR", re.compile(r"\b\d{4}[ -]?\d{4}[ -]?\d{4}\b"), "[REDACTED_AADHAAR]"),
    ("INDIAN_PHONE", re.compile(r"(?:\+91[-\s]?|(?<!\d)91[-\s]?|(?<!\d)0)?[6-9]\d{9}\b"), "[REDACTED_INDIAN_PHONE]"),
]


def redact(text: str) -> Tuple[str, Dict[str, int]]:
    """Redact sensitive tokens from text.

    Returns (redacted_text, counts_per_type). Only the redacted text should be
    sent to models or stored.
    """
    redacted = text
    counts: Dict[str, int] = {}
    for name, pattern, replacement in _PATTERNS:
        matches = pattern.findall(redacted)
        if not matches:
            continue
        counts[name] = counts.get(name, 0) + len(matches)
        redacted = pattern.sub(replacement, redacted)
    return redacted, counts
