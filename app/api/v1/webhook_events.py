"""Operational REST endpoints for inspecting ingested webhook events."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request, status

from app.api.errors import WebhookAPIError
from app.api.v1.payments import get_pagination_params
from app.core.auth import ApiPrincipal, ApiScope, require_scopes
from app.db.models import WebhookEventStatus
from app.db.repositories import get_webhook_event_by_id, list_webhook_events
from app.schemas.api import (
    PaginatedWebhookEventsResponse,
    PaginationMeta,
    PaginationParams,
    WebhookEventDetailResponse,
    WebhookEventFilterParams,
)
from app.schemas.webhook import ErrorResponse

router = APIRouter(prefix="/webhooks/events", tags=["Webhook Events"])

_AUTH_RESPONSES = {
    status.HTTP_401_UNAUTHORIZED: {
        "model": ErrorResponse,
        "description": "Missing, malformed, or invalid Bearer API credentials.",
    },
    status.HTTP_403_FORBIDDEN: {
        "model": ErrorResponse,
        "description": "Authenticated caller lacks the required `webhooks:read` scope.",
    },
    status.HTTP_422_UNPROCESSABLE_ENTITY: {
        "model": ErrorResponse,
        "description": "Invalid path identifier, filter value, or pagination parameter.",
    },
    status.HTTP_500_INTERNAL_SERVER_ERROR: {
        "model": ErrorResponse,
        "description": "API authentication misconfiguration or unexpected server error.",
    },
    status.HTTP_503_SERVICE_UNAVAILABLE: {
        "model": ErrorResponse,
        "description": "Temporary database retrieval failure.",
    },
}


def get_webhook_event_filter_params(
    provider: str | None = Query(
        default=None,
        min_length=1,
        max_length=50,
        description="Filter by payment provider (case-insensitive, e.g., razorpay).",
    ),
    event_status: WebhookEventStatus | None = Query(
        default=None,
        alias="status",
        description="Filter by webhook processing status.",
    ),
    event_type: str | None = Query(
        default=None,
        min_length=1,
        max_length=100,
        description="Filter by exact provider event type (e.g., payment.captured).",
    ),
    provider_payment_id: str | None = Query(
        default=None,
        min_length=1,
        max_length=128,
        description="Filter by gateway-assigned payment identifier.",
    ),
    payment_record_id: UUID | None = Query(
        default=None,
        description="Filter by linked payment record UUID.",
    ),
    signature_verified: bool | None = Query(
        default=None,
        description="Filter by HMAC signature verification outcome.",
    ),
    received_from: datetime | None = Query(
        default=None,
        description="Timezone-aware ISO-8601 lower bound for received_at.",
    ),
    received_to: datetime | None = Query(
        default=None,
        description="Timezone-aware ISO-8601 upper bound for received_at.",
    ),
    sort_order: Literal["asc", "desc"] = Query(
        default="desc",
        description="Sort direction by received_at (`asc` or `desc`).",
    ),
) -> WebhookEventFilterParams:
    """Validate and normalize query filters for webhook event listings."""
    return WebhookEventFilterParams(
        provider=provider,
        status=event_status,
        event_type=event_type,
        provider_payment_id=provider_payment_id,
        payment_record_id=payment_record_id,
        signature_verified=signature_verified,
        received_from=received_from,
        received_to=received_to,
        sort_order=sort_order,
    )


@router.get(
    "",
    response_model=PaginatedWebhookEventsResponse,
    summary="List ingested webhook events",
    description=(
        "Retrieve a paginated, filterable collection of webhook event processing records "
        "along with idempotency ledger metadata. Requires Bearer authentication with "
        "`webhooks:read` scope. Sensitive raw payloads and full signatures are omitted."
    ),
    responses={
        status.HTTP_200_OK: {
            "model": PaginatedWebhookEventsResponse,
            "description": "Paginated list of matching webhook events.",
        },
        **_AUTH_RESPONSES,
    },
)
def list_events(
    request: Request,
    pagination: PaginationParams = Depends(get_pagination_params),
    filters: WebhookEventFilterParams = Depends(get_webhook_event_filter_params),
    _principal: ApiPrincipal = Depends(require_scopes(ApiScope.WEBHOOKS_READ)),
) -> PaginatedWebhookEventsResponse:
    """Return paginated webhook events matching optional filters."""
    rows, total = list_webhook_events(
        request.app.state.session_factory,
        filters=filters,
        limit=pagination.limit,
        offset=pagination.offset,
    )
    items = [WebhookEventDetailResponse.from_model(row) for row in rows]
    return PaginatedWebhookEventsResponse(
        items=items,
        pagination=PaginationMeta.build(
            total=total,
            limit=pagination.limit,
            offset=pagination.offset,
            count=len(items),
        ),
    )


@router.get(
    "/{event_id}",
    response_model=WebhookEventDetailResponse,
    summary="Retrieve a webhook event by ID",
    description=(
        "Fetch a single webhook event and its idempotency ledger status by UUID. "
        "Requires Bearer authentication with `webhooks:read` scope."
    ),
    responses={
        status.HTTP_200_OK: {
            "model": WebhookEventDetailResponse,
            "description": "Requested webhook event record.",
        },
        status.HTTP_404_NOT_FOUND: {
            "model": ErrorResponse,
            "description": "Webhook event does not exist.",
        },
        **_AUTH_RESPONSES,
    },
)
def get_event(
    request: Request,
    event_id: UUID = Path(..., description="UUID of the webhook event record."),
    _principal: ApiPrincipal = Depends(require_scopes(ApiScope.WEBHOOKS_READ)),
) -> WebhookEventDetailResponse:
    """Return a single webhook event record or raise 404."""
    record = get_webhook_event_by_id(request.app.state.session_factory, str(event_id))
    if record is None:
        raise WebhookAPIError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="resource_not_found",
            message="Webhook event not found.",
        )
    return WebhookEventDetailResponse.from_model(record)
