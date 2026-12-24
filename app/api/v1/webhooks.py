"""Secure webhook ingestion routes (Day 2: HMAC verification & event persistence)."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from fastapi import APIRouter, Depends, Header, Request, status
from pydantic import ValidationError

from app.api.errors import WebhookAPIError, sanitize_validation_errors
from app.core.config import Settings
from app.core.security import (
    SIGNATURE_HEADER_NAME,
    compute_payload_sha256_hex,
    verify_hmac_signature,
)
from app.db.repositories import (
    DatabasePersistenceError,
    DuplicateWebhookEventError,
    create_authenticated_webhook_event,
)
from app.schemas.webhook import ErrorResponse, PaymentWebhookPayload, WebhookEventSummary, WebhookIngestResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["Webhooks"])


@dataclass(frozen=True)
class VerifiedWebhookRequest:
    """Verified raw HTTP body bytes and redacted signature metadata."""

    raw_body: bytes
    redacted_signature: str | None


async def verify_webhook_request(
    request: Request,
    x_webhook_signature: str | None = Header(
        default=None,
        alias=SIGNATURE_HEADER_NAME,
        description=(
            "HMAC-SHA256 digest of the exact raw request body bytes, "
            "formatted as `sha256=<64-char hex digest>`."
        ),
        examples=["sha256=3c2f8a1b9d4e7f0123456789abcdef0123456789abcdef0123456789abcdef01"],
    ),
) -> VerifiedWebhookRequest:
    """Read raw request bytes and verify the HMAC-SHA256 signature before parsing JSON."""
    settings: Settings = request.app.state.settings
    raw_body = await request.body()

    if len(raw_body) > settings.WEBHOOK_MAX_BODY_BYTES:
        raise WebhookAPIError(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            code="payload_too_large",
            message="Webhook request payload exceeds the maximum allowed size.",
        )

    redacted_signature = verify_hmac_signature(
        raw_body=raw_body,
        signature_header=x_webhook_signature,
        secret=settings.WEBHOOK_SIGNING_SECRET,
    )
    return VerifiedWebhookRequest(
        raw_body=raw_body,
        redacted_signature=redacted_signature,
    )


def _validate_json_content_type(content_type: str | None) -> None:
    if not content_type:
        raise WebhookAPIError(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            code="unsupported_content_type",
            message="Content-Type header must be application/json.",
        )
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type != "application/json" and not media_type.endswith("+json"):
        raise WebhookAPIError(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            code="unsupported_content_type",
            message="Unsupported Content-Type; expected application/json.",
        )


def _parse_and_validate_payload(raw_body: bytes) -> tuple[str, PaymentWebhookPayload]:
    try:
        raw_text = raw_body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WebhookAPIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            code="invalid_json",
            message="Webhook request body must be valid UTF-8 encoded JSON.",
        ) from exc

    if not raw_text.strip():
        raise WebhookAPIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            code="invalid_json",
            message="Webhook request body cannot be empty.",
        )

    try:
        parsed_json = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise WebhookAPIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            code="invalid_json",
            message="Malformed JSON payload.",
        ) from exc

    if not isinstance(parsed_json, dict):
        raise WebhookAPIError(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            code="validation_error",
            message="Webhook payload must be a JSON object.",
        )

    try:
        payload = PaymentWebhookPayload.model_validate(parsed_json)
    except ValidationError as exc:
        raise WebhookAPIError(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            code="validation_error",
            message="Webhook payload validation failed.",
            details=sanitize_validation_errors(exc),
        ) from exc

    return raw_text, payload


@router.post(
    "/payments",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=WebhookIngestResponse,
    summary="Ingest authenticated payment webhook event",
    description=(
        "Verifies the `X-Webhook-Signature` header (`sha256=<64-char hex digest>`) "
        "against the exact raw HTTP request body bytes in constant time using "
        "`hmac.compare_digest()` before JSON parsing or database persistence. "
        "Authenticated, valid payloads are recorded in `webhook_events` with status "
        "`received` for downstream processing."
    ),
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/PaymentWebhookPayload"},
                    "example": PaymentWebhookPayload.model_config["json_schema_extra"]["example"],
                }
            },
        }
    },
    responses={
        status.HTTP_202_ACCEPTED: {
            "model": WebhookIngestResponse,
            "description": "Webhook signature verified, payload validated, and event persisted.",
        },
        status.HTTP_400_BAD_REQUEST: {
            "model": ErrorResponse,
            "description": "Malformed JSON or invalid UTF-8 payload.",
        },
        status.HTTP_401_UNAUTHORIZED: {
            "model": ErrorResponse,
            "description": "Missing, malformed, or invalid X-Webhook-Signature header.",
        },
        status.HTTP_409_CONFLICT: {
            "model": ErrorResponse,
            "description": "Event with the same (provider, provider_event_id) already exists.",
        },
        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE: {
            "model": ErrorResponse,
            "description": "Request body exceeds WEBHOOK_MAX_BODY_BYTES.",
        },
        status.HTTP_415_UNSUPPORTED_MEDIA_TYPE: {
            "model": ErrorResponse,
            "description": "Unsupported or missing Content-Type (expected application/json).",
        },
        status.HTTP_422_UNPROCESSABLE_ENTITY: {
            "model": ErrorResponse,
            "description": "Payload schema or field validation failure.",
        },
        status.HTTP_500_INTERNAL_SERVER_ERROR: {
            "model": ErrorResponse,
            "description": "Webhook verification misconfiguration or unexpected server error.",
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "model": ErrorResponse,
            "description": "Temporary database persistence failure.",
        },
    },
)
async def ingest_payment_webhook(
    request: Request,
    verified: VerifiedWebhookRequest = Depends(verify_webhook_request),
) -> WebhookIngestResponse:
    """Authenticate, validate, and persist a provider-independent payment webhook event."""
    _validate_json_content_type(request.headers.get("content-type"))
    raw_text, payload = _parse_and_validate_payload(verified.raw_body)
    payload_hash = compute_payload_sha256_hex(verified.raw_body)
    settings: Settings = request.app.state.settings

    try:
        saved_event = create_authenticated_webhook_event(
            request.app.state.session_factory,
            payload=payload,
            raw_body_text=raw_text,
            payload_hash=payload_hash,
            redacted_signature=verified.redacted_signature,
            max_attempts=settings.WEBHOOK_MAX_RETRIES,
        )
    except DuplicateWebhookEventError as exc:
        raise WebhookAPIError(
            status_code=status.HTTP_409_CONFLICT,
            code="duplicate_webhook_event",
            message=str(exc),
        ) from exc
    except DatabasePersistenceError as exc:
        raise WebhookAPIError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="database_persistence_error",
            message=str(exc),
        ) from exc

    logger.info(
        "Authenticated webhook event persisted id=%s provider=%s event_type=%s",
        saved_event.id,
        saved_event.provider,
        saved_event.event_type,
    )
    return WebhookIngestResponse(event=WebhookEventSummary.from_model(saved_event))
