from app.guardrails import redact


def test_redact_email():
    text, counts = redact("contact admin@example.com for help")
    assert "[REDACTED_EMAIL]" in text
    assert "admin@example.com" not in text
    assert counts.get("EMAIL") == 1


def test_redact_google_api_key():
    key = "AIza" + "A" * 35
    text, counts = redact(f"key={key}")
    assert "[REDACTED_API_KEY]" in text
    assert key not in text
    assert counts.get("API_KEY_GOOGLE") == 1


def test_redact_openai_api_key():
    key = "sk-" + "abcDEF1234567890ghij"
    text, counts = redact(f"token {key}")
    assert "[REDACTED_API_KEY]" in text
    assert key not in text
    assert counts.get("API_KEY_OPENAI") == 1


def test_redact_github_api_key():
    key = "ghp_" + "A" * 36
    text, counts = redact(key)
    assert "[REDACTED_API_KEY]" in text
    assert key not in text
    assert counts.get("API_KEY_GITHUB") == 1


def test_redact_aws_api_key():
    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    text, counts = redact(f"aws {key}")
    assert "[REDACTED_API_KEY]" in text
    assert key not in text
    assert counts.get("API_KEY_AWS") == 1


def test_redact_ssn():
    text, counts = redact("SSN 123-45-6789 exposed")
    assert "[REDACTED_SSN]" in text
    assert "123-45-6789" not in text
    assert counts.get("SSN") == 1


def test_redact_aadhaar():
    text, counts = redact("aadhaar 1234 5678 9012 leaked")
    assert "[REDACTED_AADHAAR]" in text
    assert "1234 5678 9012" not in text
    assert counts.get("AADHAAR") == 1


def test_redact_indian_phone():
    text, counts = redact("call +91 9876543210 now")
    assert "[REDACTED_INDIAN_PHONE]" in text
    assert "9876543210" not in text
    assert counts.get("INDIAN_PHONE") == 1


def test_multiple_redactions_counted():
    key = "AIza" + "B" * 35
    text, counts = redact(f"a@b.com and c@d.org with {key}")
    assert counts.get("EMAIL") == 2
    assert counts.get("API_KEY_GOOGLE") == 1
    assert "a@b.com" not in text and "c@d.org" not in text and key not in text
