"""Consistent API error envelope and exception handlers."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.security import SignatureVerificationError, WebhookConfigurationError
from app.db.repositories import DatabasePersistenceError
from app.schemas.webhook import ErrorDetail, ErrorResponse

logger = logging.getLogger(__name__)


class WebhookAPIError(Exception):
    """Domain HTTP error rendered using the standard ``ErrorResponse`` schema."""

    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        message: str,
        details: list[dict[str, Any]] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details
        self.headers = headers


def sanitize_validation_errors(exc: ValidationError | RequestValidationError) -> list[dict[str, Any]]:
    """Extract safe validation error locations and messages without echoing input values."""
    sanitized: list[dict[str, Any]] = []
    for err in exc.errors():
        loc = [str(part) for part in err.get("loc", ())]
        sanitized.append(
            {
                "field": ".".join(loc) if loc else "request",
                "message": str(err.get("msg", "Invalid value.")),
                "type": str(err.get("type", "validation_error")),
            }
        )
    return sanitized


def auth_error_responses(required_scope: str) -> dict[int | str, dict[str, Any]]:
    """Return shared OpenAPI error documentation for Bearer-protected endpoints."""
    return {
        status.HTTP_401_UNAUTHORIZED: {
            "model": ErrorResponse,
            "description": "Missing, malformed, or invalid Bearer API credentials.",
        },
        status.HTTP_403_FORBIDDEN: {
            "model": ErrorResponse,
            "description": f"Authenticated caller lacks the required `{required_scope}` scope.",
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


def build_error_json_response(
    *,
    status_code: int,
    code: str,
    message: str,
    details: list[dict[str, Any]] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Serialize an ``ErrorResponse`` into a FastAPI ``JSONResponse``."""
    payload = ErrorResponse(
        error=ErrorDetail(code=code, message=message, details=details)
    )
    return JSONResponse(status_code=status_code, content=payload.model_dump(), headers=headers)


def register_exception_handlers(app: FastAPI) -> None:
    """Attach consistent exception handlers that never leak secrets or stack traces."""

    @app.exception_handler(WebhookAPIError)
    async def _handle_webhook_api_error(_request: Request, exc: WebhookAPIError) -> JSONResponse:
        return build_error_json_response(
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
            details=exc.details,
            headers=exc.headers,
        )

    @app.exception_handler(DatabasePersistenceError)
    async def _handle_database_error(
        _request: Request, exc: DatabasePersistenceError
    ) -> JSONResponse:
        return build_error_json_response(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="database_persistence_error",
            message=str(exc) or "Database operation temporarily unavailable.",
        )

    @app.exception_handler(ValidationError)
    async def _handle_pydantic_validation(
        _request: Request, exc: ValidationError
    ) -> JSONResponse:
        return build_error_json_response(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            code="validation_error",
            message="Request validation failed.",
            details=sanitize_validation_errors(exc),
        )

    @app.exception_handler(SignatureVerificationError)
    async def _handle_signature_error(
        _request: Request, exc: SignatureVerificationError
    ) -> JSONResponse:
        return build_error_json_response(
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
        )

    @app.exception_handler(WebhookConfigurationError)
    async def _handle_config_error(
        _request: Request, _exc: WebhookConfigurationError
    ) -> JSONResponse:
        return build_error_json_response(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code="webhook_configuration_error",
            message="Webhook verification is not configured.",
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_request_validation(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return build_error_json_response(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            code="validation_error",
            message="Request validation failed.",
            details=sanitize_validation_errors(exc),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(
        _request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        return build_error_json_response(
            status_code=exc.status_code,
            code="http_error",
            message=str(exc.detail) if exc.detail else "Request failed.",
        )

    @app.exception_handler(Exception)
    async def _handle_unexpected_error(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled exception during webhook request: %s", type(exc).__name__)
        return build_error_json_response(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code="internal_server_error",
            message="An unexpected internal error occurred.",
        )
