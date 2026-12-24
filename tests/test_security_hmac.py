"""Unit tests for constant-time HMAC-SHA256 webhook signature verification."""

from __future__ import annotations

import hmac
import logging

import pytest
from pydantic import SecretStr

from app.core.security import (
    InvalidSignatureError,
    MalformedSignatureError,
    MissingSignatureError,
    WebhookConfigurationError,
    build_webhook_signature,
    compute_hmac_sha256_hex,
    redact_signature_header,
    verify_hmac_signature,
)

TEST_SECRET = SecretStr("test-key-9xP2mQ7wL4nR8tV1yZ6bC3fH5jK0dA9")
SAMPLE_BODY = b'{"provider":"razorpay","event_id":"evt_001","amount_minor":125050}'


def test_valid_signature_accepted_and_returns_redacted_summary() -> None:
    signature = build_webhook_signature(SAMPLE_BODY, TEST_SECRET)
    assert signature.startswith("sha256=")
    assert len(signature) == len("sha256=") + 64

    redacted = verify_hmac_signature(SAMPLE_BODY, signature, TEST_SECRET)
    assert redacted is not None
    assert redacted.startswith("sha256=")
    assert "..." in redacted
    assert signature not in redacted


def test_valid_uppercase_hex_signature_is_accepted() -> None:
    digest = compute_hmac_sha256_hex(SAMPLE_BODY, TEST_SECRET).upper()
    redacted = verify_hmac_signature(SAMPLE_BODY, f"sha256={digest}", TEST_SECRET)
    assert redacted is not None
    assert redacted == redacted.lower()


def test_incorrect_signature_rejected() -> None:
    valid_digest = compute_hmac_sha256_hex(SAMPLE_BODY, TEST_SECRET)
    flipped_first_char = "0" if valid_digest[0] != "0" else "1"
    bad_signature = f"sha256={flipped_first_char}{valid_digest[1:]}"

    with pytest.raises(InvalidSignatureError) as exc_info:
        verify_hmac_signature(SAMPLE_BODY, bad_signature, TEST_SECRET)
    assert exc_info.value.code == "invalid_signature"


@pytest.mark.parametrize("missing_header", [None, "", "   ", "\t\n"])
def test_missing_signature_rejected(missing_header: str | None) -> None:
    with pytest.raises(MissingSignatureError) as exc_info:
        verify_hmac_signature(SAMPLE_BODY, missing_header, TEST_SECRET)
    assert exc_info.value.code == "missing_signature"


@pytest.mark.parametrize(
    "malformed_header",
    [
        "deadbeef" * 8,
        "sha1=" + ("a" * 40),
        "sha512=" + ("a" * 128),
        "SHA256=" + ("a" * 64),
        "sha256=",
        "sha256=" + ("a" * 63),
        "sha256=" + ("a" * 65),
        "sha256=" + ("g" * 64),
        f"sha256={'a' * 64},v1={'b' * 64}",
    ],
)
def test_malformed_signature_rejected(malformed_header: str) -> None:
    with pytest.raises(MalformedSignatureError) as exc_info:
        verify_hmac_signature(SAMPLE_BODY, malformed_header, TEST_SECRET)
    assert exc_info.value.code == "malformed_signature"


def test_one_byte_body_modification_breaks_verification() -> None:
    signature = build_webhook_signature(SAMPLE_BODY, TEST_SECRET)

    # Flip one digit from 125050 to 125051.
    modified_amount = SAMPLE_BODY.replace(b"125050", b"125051")
    with pytest.raises(InvalidSignatureError):
        verify_hmac_signature(modified_amount, signature, TEST_SECRET)

    # Append a single trailing space byte.
    trailing_space = SAMPLE_BODY + b" "
    with pytest.raises(InvalidSignatureError):
        verify_hmac_signature(trailing_space, signature, TEST_SECRET)


def test_verification_uses_exact_raw_bytes_not_semantic_json() -> None:
    compact_body = b'{"a":1,"b":2}'
    pretty_body = b'{\n  "b": 2,\n  "a": 1\n}'
    signature_for_compact = build_webhook_signature(compact_body, TEST_SECRET)

    assert verify_hmac_signature(compact_body, signature_for_compact, TEST_SECRET) is not None
    with pytest.raises(InvalidSignatureError):
        verify_hmac_signature(pretty_body, signature_for_compact, TEST_SECRET)


def test_constant_time_compare_digest_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[bytes | str, bytes | str]] = []
    real_compare = hmac.compare_digest

    def spy_compare_digest(a: bytes | str, b: bytes | str) -> bool:
        calls.append((a, b))
        return real_compare(a, b)

    monkeypatch.setattr(hmac, "compare_digest", spy_compare_digest)
    signature = build_webhook_signature(SAMPLE_BODY, TEST_SECRET)
    verify_hmac_signature(SAMPLE_BODY, signature, TEST_SECRET)

    assert len(calls) == 1
    assert isinstance(calls[0][0], bytes)
    assert isinstance(calls[0][1], bytes)


def test_missing_signing_secret_fails_closed() -> None:
    signature = build_webhook_signature(SAMPLE_BODY, TEST_SECRET)
    with pytest.raises(WebhookConfigurationError):
        verify_hmac_signature(SAMPLE_BODY, signature, None)
    with pytest.raises(WebhookConfigurationError):
        verify_hmac_signature(SAMPLE_BODY, signature, "")


def test_logs_never_leak_secret_full_signature_or_payload(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    bad_sig = "sha256=" + ("f" * 64)
    sensitive_body = b'{"provider":"razorpay","loan_reference":"LN-SECRET-999","amount_minor":500000}'

    with pytest.raises(InvalidSignatureError):
        verify_hmac_signature(sensitive_body, bad_sig, TEST_SECRET)

    log_output = caplog.text
    assert TEST_SECRET.get_secret_value() not in log_output
    assert "f" * 64 not in log_output
    assert "LN-SECRET-999" not in log_output
    assert redact_signature_header(None) is None
    assert redact_signature_header("invalid") == "<malformed-signature>"
