from collections.abc import AsyncIterator

import httpx
import pytest

from app.config import Settings
from app.main import create_app


@pytest.fixture
def test_settings() -> Settings:
    return Settings(
        upstream_base_url="https://upstream.test",
        connect_timeout_seconds=5.0,
        request_timeout_seconds=5.0,
        max_retries=2,
        retry_base_delay_seconds=0.001,
        retry_max_delay_seconds=0.005,
        concurrency_limit=5,
        max_csv_rows=20,
        max_upload_bytes=10_240,
    )


@pytest.fixture
async def api_client(test_settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            yield client
