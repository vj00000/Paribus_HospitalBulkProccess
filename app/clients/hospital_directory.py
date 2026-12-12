import asyncio
import random
from collections.abc import Awaitable, Callable
from uuid import UUID

import httpx

from app.config import Settings
from app.schemas.upstream import HospitalCreate, HospitalResponse


class UpstreamError(Exception):
    """Base error raised for upstream Hospital Directory API failures."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.retryable = retryable


class UpstreamClientError(UpstreamError):
    """Non-retryable 4xx error (excluding 429) from the upstream API."""

    def __init__(self, message: str, *, status_code: int) -> None:
        super().__init__(message, status_code=status_code, retryable=False)


class UpstreamRetryableError(UpstreamError):
    """Transient upstream failure (timeout, transport error, 429, or 5xx)."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message, status_code=status_code, retryable=True)


def hospital_identity_key(
    name: str,
    address: str,
    phone: str | None,
) -> tuple[str, str, str | None]:
    """Build a normalized identity key for reconciling hospitals."""
    normalized_phone = phone.strip() if phone and phone.strip() else None
    return (name.strip(), address.strip(), normalized_phone)


def _is_retryable_status(status_code: int) -> bool:
    return status_code == 429 or 500 <= status_code < 600


def _parse_retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        value = float(raw.strip())
        return max(0.0, value)
    except ValueError:
        return None


def _extract_error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict) and "detail" in payload:
            return f"HTTP {response.status_code}: {payload['detail']}"
    except ValueError:
        pass
    text = response.text.strip()
    if text:
        return f"HTTP {response.status_code}: {text[:300]}"
    return f"HTTP {response.status_code}"


class HospitalDirectoryClient:
    """Async client for the upstream Hospital Directory API with retry and reconciliation."""

    def __init__(self, http_client: httpx.AsyncClient, settings: Settings) -> None:
        self._client = http_client
        self._settings = settings

    def _compute_backoff(self, attempt: int, retry_after: float | None = None) -> float:
        exponential = min(
            self._settings.retry_max_delay_seconds,
            self._settings.retry_base_delay_seconds * (2**attempt),
        )
        jittered = random.uniform(exponential * 0.5, exponential)
        if retry_after is not None:
            return min(self._settings.retry_max_delay_seconds, max(retry_after, jittered))
        return jittered

    async def _send_once(
        self,
        method: str,
        path: str,
        *,
        json: dict | None = None,
    ) -> httpx.Response:
        try:
            response = await self._client.request(method, path, json=json)
        except httpx.TimeoutException as exc:
            raise UpstreamRetryableError(f"Request timed out: {exc}") from exc
        except httpx.TransportError as exc:
            raise UpstreamRetryableError(f"Connection error: {exc}") from exc

        if response.status_code < 400:
            return response

        detail = _extract_error_detail(response)
        if _is_retryable_status(response.status_code):
            err = UpstreamRetryableError(detail, status_code=response.status_code)
            err.retry_after = _parse_retry_after(response)  # type: ignore[attr-defined]
            raise err

        raise UpstreamClientError(detail, status_code=response.status_code)

    async def _request_with_retry(
        self,
        method: str,
        path: str,
        *,
        json: dict | None = None,
    ) -> httpx.Response:
        last_error: UpstreamRetryableError | None = None
        for attempt in range(self._settings.max_retries + 1):
            try:
                return await self._send_once(method, path, json=json)
            except UpstreamRetryableError as exc:
                last_error = exc
                if attempt >= self._settings.max_retries:
                    break
                retry_after = getattr(exc, "retry_after", None)
                await asyncio.sleep(self._compute_backoff(attempt, retry_after))

        assert last_error is not None
        raise last_error

    async def health_check(self) -> bool:
        """Check upstream root health endpoint."""
        await self._request_with_retry("GET", "/")
        return True

    async def get_batch_hospitals(self, batch_id: UUID) -> list[HospitalResponse]:
        """Fetch all hospitals currently recorded in the upstream batch."""
        response = await self._request_with_retry("GET", f"/hospitals/batch/{batch_id}")
        data = response.json()
        return [HospitalResponse.model_validate(item) for item in data]

    async def activate_batch(self, batch_id: UUID) -> None:
        """Activate all hospitals in the given upstream batch."""
        await self._request_with_retry("PATCH", f"/hospitals/batch/{batch_id}/activate")

    async def delete_batch(self, batch_id: UUID) -> None:
        """Delete all hospitals in the given upstream batch."""
        await self._request_with_retry("DELETE", f"/hospitals/batch/{batch_id}")

    async def create_hospital_once(self, payload: HospitalCreate) -> HospitalResponse:
        """Issue a single non-idempotent POST /hospitals/ request without retrying."""
        response = await self._send_once(
            "POST",
            "/hospitals/",
            json=payload.model_dump(mode="json"),
        )
        return HospitalResponse.model_validate(response.json())

    async def create_hospital(
        self,
        payload: HospitalCreate,
        *,
        reconcile_fn: Callable[[], Awaitable[HospitalResponse | None]] | None = None,
        post_fn: Callable[[], Awaitable[HospitalResponse]] | None = None,
    ) -> HospitalResponse:
        """Create a hospital, reconciling against the batch before any retry."""
        last_error: UpstreamRetryableError | None = None
        for attempt in range(self._settings.max_retries + 1):
            try:
                if post_fn is not None:
                    return await post_fn()
                return await self.create_hospital_once(payload)
            except UpstreamRetryableError as exc:
                last_error = exc
                if attempt < self._settings.max_retries:
                    retry_after = getattr(exc, "retry_after", None)
                    await asyncio.sleep(self._compute_backoff(attempt, retry_after))

                if reconcile_fn is not None:
                    reconciled = await reconcile_fn()
                    if reconciled is not None:
                        return reconciled

                if attempt >= self._settings.max_retries:
                    break

        assert last_error is not None
        raise last_error
