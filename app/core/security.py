"""Provider-independent HMAC-SHA256 webhook signature verification.

Signature header contract:
    Header name : ``X-Webhook-Signature``
    Header value: ``sha256=<64-character hex-encoded HMAC-SHA256 digest>``

The digest is computed over the exact raw HTTP request body bytes using
``WEBHOOK_SIGNING_SECRET`` and compared in constant time with
``hmac.compare_digest()`` before any JSON parsing or database activity.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import string

from pydantic import SecretStr

logger = logging.getLogger(__name__)

SIGNATURE_HEADER_NAME = "X-Webhook-Signature"
SIGNATURE_SCHEME = "sha256"
_HEX_DIGEST_LENGTH = 64
_HEX_CHARS = frozenset(string.hexdigits)


class WebhookConfigurationError(Exception):
    """Raised when webhook verification cannot run due to missing server configuration."""


class SignatureVerificationError(Exception):
    """Base error for rejected webhook authentication attempts."""

    status_code: int = 401
    code: str = "invalid_signature"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        self.message = message


class MissingSignatureError(SignatureVerificationError):
    """Raised when the signature header is absent or empty."""

    code = "missing_signature"


class MalformedSignatureError(SignatureVerificationError):
    """Raised when the signature header does not match ``sha256=<64_hex_chars>``."""

    code = "malformed_signature"


class InvalidSignatureError(SignatureVerificationError):
    """Raised when the HMAC-SHA256 digest does not match the raw request body."""

    code = "invalid_signature"


def compute_payload_sha256_hex(raw_body: bytes) -> str:
    """Return the lowercase SHA-256 hex digest of the raw request bytes."""
    if not isinstance(raw_body, (bytes, bytearray)):
        raise TypeError("raw_body must be bytes.")
    return hashlib.sha256(raw_body).hexdigest()


def compute_hmac_sha256_hex(raw_body: bytes, secret: SecretStr | str) -> str:
    """Compute the lowercase HMAC-SHA256 hex digest for ``raw_body``."""
    if not isinstance(raw_body, (bytes, bytearray)):
        raise TypeError("raw_body must be bytes.")
    raw_secret = secret.get_secret_value() if isinstance(secret, SecretStr) else secret
    if not raw_secret:
        raise WebhookConfigurationError("Webhook verification secret is not configured.")
    return hmac.new(raw_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def build_webhook_signature(raw_body: bytes, secret: SecretStr | str) -> str:
    """Build a canonical ``X-Webhook-Signature`` header value."""
    return f"{SIGNATURE_SCHEME}={compute_hmac_sha256_hex(raw_body, secret)}"


def parse_signature_header(signature_header: str | None) -> str:
    """Validate and extract the normalized lowercase hex digest from ``X-Webhook-Signature``."""
    if signature_header is None or not signature_header.strip():
        raise MissingSignatureError("Missing X-Webhook-Signature header.")

    trimmed = signature_header.strip()
    scheme, separator, digest = trimmed.partition("=")
    if not separator or scheme != SIGNATURE_SCHEME:
        raise MalformedSignatureError(
            "Malformed X-Webhook-Signature header; expected 'sha256=<64-char hex digest>'."
        )

    if len(digest) != _HEX_DIGEST_LENGTH or not all(ch in _HEX_CHARS for ch in digest):
        raise MalformedSignatureError(
            "Malformed X-Webhook-Signature digest; expected 64 hexadecimal characters."
        )

    return digest.lower()


def redact_signature_header(signature_header: str | None) -> str | None:
    """Return a non-sensitive truncated summary suitable for logs or audit metadata."""
    if signature_header is None or not signature_header.strip():
        return None
    try:
        digest = parse_signature_header(signature_header)
    except SignatureVerificationError:
        return "<malformed-signature>"
    return f"{SIGNATURE_SCHEME}={digest[:8]}...{digest[-4:]}"


def verify_hmac_signature(
    raw_body: bytes,
    signature_header: str | None,
    secret: SecretStr | str | None,
) -> str | None:
    """Verify ``X-Webhook-Signature`` against exact ``raw_body`` bytes.

    Returns a redacted signature summary on success. Raises
    ``WebhookConfigurationError`` if no signing secret is configured, or a
    ``SignatureVerificationError`` subclass on authentication failure.
    """
    raw_secret = secret.get_secret_value() if isinstance(secret, SecretStr) else secret
    if not raw_secret:
        logger.error("Webhook signature verification rejected: signing secret is not configured.")
        raise WebhookConfigurationError("Webhook verification is not configured.")

    try:
        provided_digest = parse_signature_header(signature_header)
    except SignatureVerificationError as exc:
        logger.warning(
            "Webhook signature verification failed reason=%s body_bytes=%d header_present=%s",
            exc.code,
            len(raw_body),
            signature_header is not None,
        )
        raise

    expected_digest = compute_hmac_sha256_hex(raw_body, raw_secret)
    if not hmac.compare_digest(expected_digest.encode("ascii"), provided_digest.encode("ascii")):
        logger.warning(
            "Webhook signature verification failed reason=digest_mismatch body_bytes=%d",
            len(raw_body),
        )
        raise InvalidSignatureError("Webhook signature verification failed.")

    return redact_signature_header(signature_header)
