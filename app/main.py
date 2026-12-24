"""FastAPI application factory for the Idempotent Payment Webhook Service."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from sqlalchemy import Engine

from app.api.errors import register_exception_handlers
from app.api.v1.webhooks import router as webhooks_router
from app.core.config import Settings, get_settings
from app.db.session import create_db_engine, create_session_factory
from app.schemas.webhook import PaymentWebhookPayload

_OPENAPI_DESCRIPTION = (
    "Provider-independent payment webhook ingestion service for micro-lending operations in India.\n\n"
    "### Authentication Contract\n"
    "- Header: `X-Webhook-Signature`\n"
    "- Format: `sha256=<64-character hexadecimal HMAC-SHA256 digest>`\n"
    "- Verification: Computed over the exact raw HTTP request body bytes and compared in constant "
    "time via `hmac.compare_digest()` before JSON parsing or database writes.\n\n"
    "### India Locale Conventions\n"
    "- Monetary amounts are represented in exact integer minor units (paise for `INR`).\n"
    "- Stored timestamps are timezone-aware UTC; responses include IST (`Asia/Kolkata`, "
    "`DD/MM/YYYY HH:MM:SS IST`) presentation fields."
)


def create_app(
    settings: Settings | None = None,
    *,
    engine: Engine | None = None,
) -> FastAPI:
    """Construct and configure the FastAPI application instance."""
    cfg = settings or get_settings()
    owns_engine = engine is None
    db_engine = engine or create_db_engine(cfg)
    session_factory = create_session_factory(db_engine)
    expose_docs = cfg.APP_ENV in {"development", "testing"}

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if owns_engine:
                db_engine.dispose()

    application = FastAPI(
        title=cfg.APP_NAME,
        version="0.1.0",
        description=_OPENAPI_DESCRIPTION,
        docs_url="/docs" if expose_docs else None,
        redoc_url="/redoc" if expose_docs else None,
        openapi_url="/openapi.json" if expose_docs else None,
        lifespan=lifespan,
    )

    application.state.settings = cfg
    application.state.engine = db_engine
    application.state.session_factory = session_factory

    register_exception_handlers(application)
    application.include_router(webhooks_router, prefix="/api/v1")

    def custom_openapi() -> dict[str, Any]:
        if application.openapi_schema is not None:
            return application.openapi_schema
        schema = get_openapi(
            title=application.title,
            version=application.version,
            description=application.description,
            routes=application.routes,
        )
        components = schema.setdefault("components", {})
        schemas = components.setdefault("schemas", {})
        schemas["PaymentWebhookPayload"] = PaymentWebhookPayload.model_json_schema(
            ref_template="#/components/schemas/{model}"
        )
        application.openapi_schema = schema
        return application.openapi_schema

    application.openapi = custom_openapi  # type: ignore[method-assign]
    return application


app = create_app()
