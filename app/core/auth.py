"""Constant-time Bearer API key authentication and scope-based authorization.

Protects operational REST endpoints (`GET /api/v1/payments*` and
`GET /api/v1/webhooks/events*`) while keeping webhook ingestion protected by
HMAC-SHA256 signature verification.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from fastapi import Depends, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.api.errors import WebhookAPIError
from app.core.config import Settings

logger = logging.getLogger(__name__)

_bearer_scheme = HTTPBearer(
    scheme_name="BearerApiKey",
    description=(
        "API key passed as `Authorization: Bearer <api_key>`. "
        "Configured via `API_ACCESS_KEY` (full read access) or "
        "`API_WEBHOOK_READONLY_KEY` (`webhooks:read` scope only)."
    ),
    auto_error=False,
)


class ApiScope(StrEnum):
    """Authorization scopes for operational REST API endpoints."""

    PAYMENTS_READ = "payments:read"
    WEBHOOKS_READ = "webhooks:read"


@dataclass(frozen=True)
class ApiPrincipal:
    """Authenticated API caller identity and granted scopes."""

    role: str
    scopes: frozenset[ApiScope]


def _digest_secret(value: str) -> bytes:
    """Hash secrets to fixed 32-byte digests before constant-time comparison."""
    return hashlib.sha256(value.encode("utf-8")).digest()


def _configured_principals(settings: Settings) -> list[tuple[bytes, ApiPrincipal]]:
    principals: list[tuple[bytes, ApiPrincipal]] = []
    if settings.API_ACCESS_KEY is not None:
        principals.append(
            (
                _digest_secret(settings.API_ACCESS_KEY.get_secret_value()),
                ApiPrincipal(
                    role="ops_reader",
                    scopes=frozenset({ApiScope.PAYMENTS_READ, ApiScope.WEBHOOKS_READ}),
                ),
            )
        )
    if settings.API_WEBHOOK_READONLY_KEY is not None:
        principals.append(
            (
                _digest_secret(settings.API_WEBHOOK_READONLY_KEY.get_secret_value()),
                ApiPrincipal(
                    role="webhook_auditor",
                    scopes=frozenset({ApiScope.WEBHOOKS_READ}),
                ),
            )
        )
    return principals


def authenticate_bearer_token(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Security(_bearer_scheme),
) -> ApiPrincipal:
    """Authenticate an incoming REST request via ``Authorization: Bearer <api_key>``."""
    settings: Settings = request.app.state.settings
    configured = _configured_principals(settings)
    if not configured:
        logger.error("API authentication rejected: no API keys are configured.")
        raise WebhookAPIError(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code="api_auth_configuration_error",
            message="API authentication is not configured.",
        )

    raw_auth_header = request.headers.get("authorization")
    if credentials is None:
        if raw_auth_header and raw_auth_header.strip():
            logger.warning("API authentication failed reason=invalid_scheme")
            raise WebhookAPIError(
                status_code=status.HTTP_401_UNAUTHORIZED,
                code="invalid_authentication_scheme",
                message="Authorization header must use the Bearer scheme.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        logger.warning("API authentication failed reason=missing_credentials")
        raise WebhookAPIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="missing_credentials",
            message="Missing Authorization Bearer credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = credentials.credentials.strip()
    if credentials.scheme.lower() != "bearer" or not token:
        logger.warning("API authentication failed reason=malformed_bearer_token")
        raise WebhookAPIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="invalid_authentication_scheme",
            message="Invalid Authorization Bearer token format.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    presented_digest = _digest_secret(token)
    matched_principal: ApiPrincipal | None = None
    # Iterate through all configured keys without early return to avoid timing leaks.
    for expected_digest, principal in configured:
        if hmac.compare_digest(expected_digest, presented_digest):
            matched_principal = principal

    if matched_principal is None:
        logger.warning("API authentication failed reason=invalid_credentials")
        raise WebhookAPIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="invalid_credentials",
            message="Invalid API credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return matched_principal


def require_scopes(*required_scopes: ApiScope) -> Callable[..., ApiPrincipal]:
    """Build a FastAPI dependency enforcing authenticated scopes (401/403)."""
    required = frozenset(required_scopes)

    def _authorize(
        principal: ApiPrincipal = Depends(authenticate_bearer_token),
    ) -> ApiPrincipal:
        if not required.issubset(principal.scopes):
            missing = ", ".join(sorted(scope.value for scope in required - principal.scopes))
            logger.warning(
                "API authorization failed role=%s missing_scopes=%s",
                principal.role,
                missing,
            )
            raise WebhookAPIError(
                status_code=status.HTTP_403_FORBIDDEN,
                code="insufficient_permissions",
                message=f"Insufficient permissions; missing required scope: {missing}.",
            )
        return principal

    return _authorize
