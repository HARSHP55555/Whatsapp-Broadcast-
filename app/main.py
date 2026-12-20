"""
WhatsApp Bot - Main Application
Inbound bot and outbound (template) messaging over the WhatsApp Cloud API.
"""
import asyncio
from contextlib import asynccontextmanager
from typing import List

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import uvicorn

from app.config import settings
from app.routers import admin, webhook
from app.services import events
from app.utils.logger import setup_logging
from app.services.database import Database

# Setup logging
logger = setup_logging()


def validate_startup_settings() -> None:
    """Fail fast on configuration that would leave the webhook unprotected."""
    settings.validate_whatsapp_configuration()
    if not settings.WHATSAPP_APP_SECRET and not settings.ALLOW_UNSIGNED_WEBHOOKS:
        raise RuntimeError(
            "WHATSAPP_APP_SECRET is not set. Set it, or set "
            "ALLOW_UNSIGNED_WEBHOOKS=true for local development only."
        )


def allowed_origins() -> List[str]:
    """CORS origins from ADMIN_ALLOWED_ORIGINS (comma separated). Empty means none."""
    return [
        origin.strip()
        for origin in settings.ADMIN_ALLOWED_ORIGINS.split(",")
        if origin.strip()
    ]


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Validate configuration, connect to the database and run the event sweeper."""
    logger.info("Starting WhatsApp Bot application...")
    validate_startup_settings()
    db = Database()
    try:
        await db.connect()
    except Exception as error:
        logger.error("Failed to connect to database: %s", type(error).__name__)
        raise RuntimeError("Database is unreachable, refusing to start") from error
    logger.info("Database connected successfully")
    sweeper = asyncio.create_task(events.run_sweeper())
    logger.info(f"Application started in {settings.ENVIRONMENT} mode")
    try:
        yield
    finally:
        logger.info("Shutting down WhatsApp Bot application...")
        sweeper.cancel()
        try:
            await sweeper
        except asyncio.CancelledError:
            pass
        try:
            await db.close()
        except Exception as error:
            logger.error("Error closing database: %s", type(error).__name__)
        await webhook.message_handler.whatsapp.close()


def create_app() -> FastAPI:
    """Build the FastAPI app. Nothing connects until the lifespan runs."""
    application = FastAPI(
        title="WhatsApp Bot",
        description="WhatsApp bot and outbound template messaging using FastAPI and the WhatsApp Cloud API",
        version="1.0.0",
        docs_url="/docs" if settings.ENVIRONMENT == "development" else None,
        redoc_url="/redoc" if settings.ENVIRONMENT == "development" else None,
        lifespan=lifespan,
    )

    origins = allowed_origins()
    if origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["Content-Type", "X-API-Key"],
        )

    application.include_router(webhook.router, prefix="/webhook", tags=["webhook"])
    application.include_router(admin.router, prefix="/admin", tags=["admin"])

    @application.get("/")
    async def root():
        """Root endpoint"""
        return {
            "message": "WhatsApp Bot API",
            "version": "1.0.0",
            "status": "running",
            "docs": "/docs" if settings.ENVIRONMENT == "development" else "disabled"
        }

    @application.get("/health")
    async def health_check():
        """Health check endpoint. Returns 503 with a generic body when the database is down."""
        try:
            db_connected = await Database().ping()
        except Exception as error:
            logger.error("Health check failed: %s", type(error).__name__)
            db_connected = False
        if not db_connected:
            return JSONResponse(
                status_code=503,
                content={"status": "unhealthy", "database": "disconnected"},
            )
        return JSONResponse(
            status_code=200,
            content={
                "status": "healthy",
                "database": "connected",
                "environment": settings.ENVIRONMENT
            }
        )

    return application


app = create_app()


if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host=settings.APP_HOST,
        port=settings.APP_PORT,
        reload=settings.ENVIRONMENT == "development",
        log_level=settings.LOG_LEVEL.lower()
    )
