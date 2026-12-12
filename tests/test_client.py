import uuid

import httpx
import pytest
import respx

from app.clients.hospital_directory import (
    HospitalDirectoryClient,
    UpstreamClientError,
    UpstreamRetryableError,
    hospital_identity_key,
)
from app.config import Settings
from app.schemas.upstream import HospitalCreate


def _fast_settings() -> Settings:
    return Settings(
        upstream_base_url="https://upstream.test",
        max_retries=2,
        retry_base_delay_seconds=0.001,
        retry_max_delay_seconds=0.005,
    )


def test_hospital_identity_key_normalization() -> None:
    assert hospital_identity_key("  General ", " 123 Main ", "  ") == (
        "General",
        "123 Main",
        None,
    )
    assert hospital_identity_key("General", "123 Main", " 555-1234 ") == (
        "General",
        "123 Main",
        "555-1234",
    )


@respx.mock
async def test_client_does_not_retry_422() -> None:
    settings = _fast_settings()
    route = respx.post("https://upstream.test/hospitals/").mock(
        return_value=httpx.Response(422, json={"detail": [{"msg": "field required"}]})
    )
    async with httpx.AsyncClient(base_url=settings.upstream_base_url) as http_client:
        client = HospitalDirectoryClient(http_client, settings)
        with pytest.raises(UpstreamClientError) as exc_info:
            await client.create_hospital(
                HospitalCreate(name="General", address="123 Main", phone=None)
            )

    assert exc_info.value.status_code == 422
    assert route.call_count == 1


@respx.mock
async def test_client_retries_503_then_succeeds_for_activate() -> None:
    settings = _fast_settings()
    batch_id = uuid.uuid4()
    route = respx.patch(f"https://upstream.test/hospitals/batch/{batch_id}/activate").mock(
        side_effect=[
            httpx.Response(503, text="Service Unavailable"),
            httpx.Response(429, headers={"Retry-After": "0.001"}, text="Too Many Requests"),
            httpx.Response(200, json={"activated": True}),
        ]
    )
    async with httpx.AsyncClient(base_url=settings.upstream_base_url) as http_client:
        client = HospitalDirectoryClient(http_client, settings)
        await client.activate_batch(batch_id)

    assert route.call_count == 3


@respx.mock
async def test_client_reconciles_after_timeout_without_recreating() -> None:
    settings = _fast_settings()
    batch_id = uuid.uuid4()
    create_route = respx.post("https://upstream.test/hospitals/").mock(
        side_effect=httpx.ReadTimeout("timed out")
    )
    batch_route = respx.get(f"https://upstream.test/hospitals/batch/{batch_id}").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": 99,
                    "name": "General",
                    "address": "123 Main",
                    "phone": "555-0100",
                    "creation_batch_id": str(batch_id),
                    "active": False,
                }
            ],
        )
    )

    async with httpx.AsyncClient(base_url=settings.upstream_base_url) as http_client:
        client = HospitalDirectoryClient(http_client, settings)

        async def reconcile() -> object:
            hospitals = await client.get_batch_hospitals(batch_id)
            return hospitals[0] if hospitals else None

        created = await client.create_hospital(
            HospitalCreate(
                name="General",
                address="123 Main",
                phone="555-0100",
                creation_batch_id=batch_id,
            ),
            reconcile_fn=reconcile,  # type: ignore[arg-type]
        )

    assert created.id == 99
    assert create_route.call_count == 1
    assert batch_route.call_count == 1


@respx.mock
async def test_client_exhausts_retries_and_raises() -> None:
    settings = _fast_settings()
    route = respx.post("https://upstream.test/hospitals/").mock(
        side_effect=httpx.ConnectError("connection refused")
    )
    async with httpx.AsyncClient(base_url=settings.upstream_base_url) as http_client:
        client = HospitalDirectoryClient(http_client, settings)
        with pytest.raises(UpstreamRetryableError):
            await client.create_hospital(HospitalCreate(name="General", address="123 Main"))

    assert route.call_count == settings.max_retries + 1
