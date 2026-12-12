from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from app.api.routes import router
from app.clients.hospital_directory import HospitalDirectoryClient
from app.config import Settings, get_settings
from app.repositories.batch_store import InMemoryBatchRepository
from app.services.bulk_processor import BulkProcessor


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build and configure the FastAPI application with a shared async HTTP client."""
    resolved_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        timeout = httpx.Timeout(
            connect=resolved_settings.connect_timeout_seconds,
            read=resolved_settings.request_timeout_seconds,
            write=resolved_settings.request_timeout_seconds,
            pool=resolved_settings.connect_timeout_seconds,
        )
        async with httpx.AsyncClient(
            base_url=resolved_settings.upstream_base_url,
            timeout=timeout,
        ) as http_client:
            upstream_client = HospitalDirectoryClient(http_client, resolved_settings)
            batch_repo = InMemoryBatchRepository()
            bulk_processor = BulkProcessor(
                client=upstream_client,
                repository=batch_repo,
                settings=resolved_settings,
            )
            app.state.settings = resolved_settings
            app.state.http_client = http_client
            app.state.upstream_client = upstream_client
            app.state.batch_repo = batch_repo
            app.state.bulk_processor = bulk_processor
            try:
                yield
            finally:
                await bulk_processor.shutdown()

    app = FastAPI(
        title=resolved_settings.app_name,
        version=resolved_settings.app_version,
        lifespan=lifespan,
    )
    app.include_router(router)
    return app


app = create_app()
