"""Operational REST endpoints for inspecting payment records and their events."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request, status

from app.api.errors import WebhookAPIError
from app.core.auth import ApiPrincipal, ApiScope, require_scopes
from app.db.models import PaymentStatus, WebhookEventStatus
from app.db.repositories import (
    get_payment_record_by_id,
    list_payment_records,
    list_webhook_events,
)
from app.schemas.api import (
    PaginatedPaymentsResponse,
    PaginatedWebhookEventsResponse,
    PaginationMeta,
    PaginationParams,
    PaymentFilterParams,
    PaymentRecordResponse,
    WebhookEventDetailResponse,
    WebhookEventFilterParams,
)
from app.schemas.webhook import ErrorResponse

router = APIRouter(prefix="/payments", tags=["Payments"])

_AUTH_RESPONSES = {
    status.HTTP_401_UNAUTHORIZED: {
        "model": ErrorResponse,
        "description": "Missing, malformed, or invalid Bearer API credentials.",
    },
    status.HTTP_403_FORBIDDEN: {
        "model": ErrorResponse,
        "description": "Authenticated caller lacks the required `payments:read` scope.",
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


def get_pagination_params(
    limit: int = Query(default=20, ge=1, le=100, description="Maximum records per page (1–100)."),
    offset: int = Query(default=0, ge=0, le=100_000, description="Zero-based pagination offset."),
) -> PaginationParams:
    """Validate and package pagination query parameters."""
    return PaginationParams(limit=limit, offset=offset)


def get_payment_filter_params(
    provider: str | None = Query(
        default=None,
        min_length=1,
        max_length=50,
        description="Filter by payment provider (case-insensitive, e.g., razorpay).",
    ),
    payment_status: PaymentStatus | None = Query(
        default=None,
        alias="status",
        description="Filter by canonical payment status.",
    ),
    loan_reference: str | None = Query(
        default=None,
        min_length=1,
        max_length=64,
        description="Filter by micro-lending loan reference.",
    ),
    merchant_reference: str | None = Query(
        default=None,
        min_length=1,
        max_length=64,
        description="Filter by merchant / shop-owner reference.",
    ),
    provider_payment_id: str | None = Query(
        default=None,
        min_length=1,
        max_length=128,
        description="Filter by gateway-assigned payment identifier.",
    ),
    currency: str | None = Query(
        default=None,
        min_length=3,
        max_length=3,
        description="Three-letter uppercase ISO 4217 currency code (e.g., INR).",
    ),
    created_from: datetime | None = Query(
        default=None,
        description="Timezone-aware ISO-8601 lower bound for created_at.",
    ),
    created_to: datetime | None = Query(
        default=None,
        description="Timezone-aware ISO-8601 upper bound for created_at.",
    ),
    sort_order: Literal["asc", "desc"] = Query(
        default="desc",
        description="Sort direction by creation time (`asc` or `desc`).",
    ),
) -> PaymentFilterParams:
    """Validate and normalize query filters for payment listings."""
    return PaymentFilterParams(
        provider=provider,
        status=payment_status,
        loan_reference=loan_reference,
        merchant_reference=merchant_reference,
        provider_payment_id=provider_payment_id,
        currency=currency,
        created_from=created_from,
        created_to=created_to,
        sort_order=sort_order,
    )


@router.get(
    "",
    response_model=PaginatedPaymentsResponse,
    summary="List payment records",
    description=(
        "Retrieve a paginated, filterable collection of payment records. "
        "Requires Bearer authentication with `payments:read` scope. "
        "Monetary amounts use exact integer minor units (`INR` paise) with formatted INR output, "
        "and timestamps are returned in both UTC and `Asia/Kolkata` (IST)."
    ),
    responses={
        status.HTTP_200_OK: {
            "model": PaginatedPaymentsResponse,
            "description": "Paginated list of matching payment records.",
        },
        **_AUTH_RESPONSES,
    },
)
def list_payments(
    request: Request,
    pagination: PaginationParams = Depends(get_pagination_params),
    filters: PaymentFilterParams = Depends(get_payment_filter_params),
    _principal: ApiPrincipal = Depends(require_scopes(ApiScope.PAYMENTS_READ)),
) -> PaginatedPaymentsResponse:
    """Return paginated payment records matching optional filters."""
    rows, total = list_payment_records(
        request.app.state.session_factory,
        filters=filters,
        limit=pagination.limit,
        offset=pagination.offset,
    )
    items = [PaymentRecordResponse.from_model(row) for row in rows]
    return PaginatedPaymentsResponse(
        items=items,
        pagination=PaginationMeta.build(
            total=total,
            limit=pagination.limit,
            offset=pagination.offset,
            count=len(items),
        ),
    )


@router.get(
    "/{payment_id}",
    response_model=PaymentRecordResponse,
    summary="Retrieve a payment record by ID",
    description="Fetch a single canonical payment record by UUID. Requires `payments:read` scope.",
    responses={
        status.HTTP_200_OK: {
            "model": PaymentRecordResponse,
            "description": "Requested payment record.",
        },
        status.HTTP_404_NOT_FOUND: {
            "model": ErrorResponse,
            "description": "Payment record does not exist.",
        },
        **_AUTH_RESPONSES,
    },
)
def get_payment(
    request: Request,
    payment_id: UUID = Path(..., description="UUID of the payment record."),
    _principal: ApiPrincipal = Depends(require_scopes(ApiScope.PAYMENTS_READ)),
) -> PaymentRecordResponse:
    """Return a single payment record or raise 404."""
    record = get_payment_record_by_id(request.app.state.session_factory, str(payment_id))
    if record is None:
        raise WebhookAPIError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="resource_not_found",
            message="Payment record not found.",
        )
    return PaymentRecordResponse.from_model(record)


@router.get(
    "/{payment_id}/events",
    response_model=PaginatedWebhookEventsResponse,
    summary="List webhook events associated with a payment record",
    description=(
        "Fetch paginated webhook events linked to the specified payment record UUID. "
        "Requires `payments:read` scope."
    ),
    responses={
        status.HTTP_200_OK: {
            "model": PaginatedWebhookEventsResponse,
            "description": "Paginated webhook events linked to the payment record.",
        },
        status.HTTP_404_NOT_FOUND: {
            "model": ErrorResponse,
            "description": "Parent payment record does not exist.",
        },
        **_AUTH_RESPONSES,
    },
)
def list_payment_events(
    request: Request,
    payment_id: UUID = Path(..., description="UUID of the parent payment record."),
    pagination: PaginationParams = Depends(get_pagination_params),
    event_status: WebhookEventStatus | None = Query(
        default=None,
        alias="status",
        description="Filter linked webhook events by processing status.",
    ),
    sort_order: Literal["asc", "desc"] = Query(
        default="desc",
        description="Sort direction by received_at (`asc` or `desc`).",
    ),
    _principal: ApiPrincipal = Depends(require_scopes(ApiScope.PAYMENTS_READ)),
) -> PaginatedWebhookEventsResponse:
    """Return paginated webhook events linked to a specific payment record."""
    payment = get_payment_record_by_id(request.app.state.session_factory, str(payment_id))
    if payment is None:
        raise WebhookAPIError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="resource_not_found",
            message="Payment record not found.",
        )

    filters = WebhookEventFilterParams(
        payment_record_id=payment_id,
        status=event_status,
        sort_order=sort_order,
    )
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
