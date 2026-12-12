import asyncio
import time
import uuid
from collections import Counter, defaultdict
from uuid import UUID

from app.clients.hospital_directory import (
    HospitalDirectoryClient,
    UpstreamError,
    hospital_identity_key,
)
from app.config import Settings
from app.repositories.batch_store import BatchRecord, BatchRepository, BatchRowRecord
from app.schemas.bulk import (
    BulkAcceptedResponse,
    BulkBatchResponse,
    HospitalCSVRow,
    HospitalRowStatus,
)
from app.schemas.upstream import HospitalCreate, HospitalResponse


class BatchNotFoundError(Exception):
    """Raised when a requested batch ID does not exist."""


class BatchConflictError(Exception):
    """Raised when attempting to resume a batch that is already running."""


class BulkProcessor:
    """Orchestrates concurrent hospital creation, reconciliation, activation, and resume."""

    def __init__(
        self,
        client: HospitalDirectoryClient,
        repository: BatchRepository,
        settings: Settings,
    ) -> None:
        self._client = client
        self._repo = repository
        self._settings = settings
        self._background_tasks: set[asyncio.Task[None]] = set()

    async def shutdown(self) -> None:
        """Cancel and await any active background batch tasks on app shutdown."""
        if not self._background_tasks:
            return
        tasks = list(self._background_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def start_batch(
        self,
        rows: list[HospitalCSVRow],
        *,
        background: bool = False,
    ) -> BulkBatchResponse | BulkAcceptedResponse:
        """Create a new batch and run it either synchronously or in the background."""
        batch = BatchRecord(
            batch_id=uuid.uuid4(),
            rows=[
                BatchRowRecord(
                    row=item.row,
                    name=item.name,
                    address=item.address,
                    phone=item.phone,
                )
                for item in rows
            ],
        )
        await self._repo.create(batch)

        if background:
            batch.in_progress = True
            batch.started_at = time.monotonic()
            task = asyncio.create_task(self._run_background_batch(batch))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            return BulkAcceptedResponse(
                batch_id=batch.batch_id,
                total_hospitals=len(batch.rows),
            )

        batch.in_progress = True
        batch.started_at = time.monotonic()
        await self._execute_batch(batch, reconcile_first=False)
        return batch.to_response()

    async def get_batch(self, batch_id: UUID) -> BulkBatchResponse:
        """Return current progress and results for a batch."""
        batch = await self._repo.get(batch_id)
        if batch is None:
            raise BatchNotFoundError(f"Batch {batch_id} not found")
        return batch.to_response()

    async def resume_batch(self, batch_id: UUID) -> BulkBatchResponse:
        """Resume an incomplete or unactivated batch without duplicating hospitals."""
        batch = await self._repo.get(batch_id)
        if batch is None:
            raise BatchNotFoundError(f"Batch {batch_id} not found")

        if batch.in_progress or batch.lock.locked():
            raise BatchConflictError(f"Batch {batch_id} is already being processed")

        if all(r.hospital_id is not None for r in batch.rows) and batch.batch_activated:
            return batch.to_response()

        batch.in_progress = True
        batch.started_at = time.monotonic()
        await self._execute_batch(batch, reconcile_first=True)
        return batch.to_response()

    async def _run_background_batch(self, batch: BatchRecord) -> None:
        try:
            await self._execute_batch(batch, reconcile_first=False)
        except asyncio.CancelledError:
            batch.in_progress = False
            batch.started_at = None
            raise

    async def _execute_batch(self, batch: BatchRecord, *, reconcile_first: bool) -> None:
        async with batch.lock:
            started = batch.started_at if batch.started_at is not None else time.monotonic()
            batch.in_progress = True
            batch.started_at = started
            batch.activation_error = None

            try:
                if reconcile_first:
                    try:
                        await self._reconcile_batch_from_upstream(batch)
                    except UpstreamError as exc:
                        for row in batch.rows:
                            if row.hospital_id is None:
                                row.status = HospitalRowStatus.FAILED
                                row.error = (
                                    f"Failed to reconcile upstream batch before resume: "
                                    f"{exc.message}"
                                )
                        return

                unfinished = [row for row in batch.rows if row.hospital_id is None]
                for row in unfinished:
                    row.status = HospitalRowStatus.PENDING
                    row.error = None

                if unfinished:
                    semaphore = asyncio.Semaphore(self._settings.concurrency_limit)
                    in_flight_by_key: Counter[tuple[str, str, str | None]] = Counter()
                    in_flight_cond = asyncio.Condition()

                    await asyncio.gather(
                        *(
                            self._process_row(
                                batch=batch,
                                row=row,
                                semaphore=semaphore,
                                in_flight_by_key=in_flight_by_key,
                                in_flight_cond=in_flight_cond,
                            )
                            for row in unfinished
                        )
                    )

                await self._finalize_batch_activation(batch)
            finally:
                elapsed = time.monotonic() - started
                batch.accumulated_seconds = round(batch.accumulated_seconds + elapsed, 3)
                batch.in_progress = False
                batch.started_at = None
                await self._repo.save(batch)

    async def _reconcile_batch_from_upstream(self, batch: BatchRecord) -> None:
        existing = await self._client.get_batch_hospitals(batch.batch_id)
        async with batch.reconcile_lock:
            claimed_ids = {r.hospital_id for r in batch.rows if r.hospital_id is not None}
            unclaimed_by_key: dict[tuple[str, str, str | None], list[HospitalResponse]] = (
                defaultdict(list)
            )
            for hospital in existing:
                if hospital.id not in claimed_ids:
                    key = hospital_identity_key(
                        hospital.name,
                        hospital.address,
                        hospital.phone,
                    )
                    unclaimed_by_key[key].append(hospital)

            for row in batch.rows:
                if row.hospital_id is not None:
                    continue
                key = hospital_identity_key(row.name, row.address, row.phone)
                candidates = unclaimed_by_key.get(key)
                if candidates:
                    matched = candidates.pop(0)
                    row.hospital_id = matched.id
                    row.error = None
                    row.status = (
                        HospitalRowStatus.CREATED_AND_ACTIVATED
                        if matched.active
                        else HospitalRowStatus.CREATED_PENDING_ACTIVATION
                    )

            if (
                batch.rows
                and all(r.hospital_id is not None for r in batch.rows)
                and existing
                and all(h.active for h in existing)
                and len(existing) >= len(batch.rows)
                and all(r.status == HospitalRowStatus.CREATED_AND_ACTIVATED for r in batch.rows)
            ):
                # Upstream already shows every hospital in the batch active.
                batch.batch_activated = True

    async def _process_row(
        self,
        *,
        batch: BatchRecord,
        row: BatchRowRecord,
        semaphore: asyncio.Semaphore,
        in_flight_by_key: Counter[tuple[str, str, str | None]],
        in_flight_cond: asyncio.Condition,
    ) -> None:
        key = hospital_identity_key(row.name, row.address, row.phone)
        payload = HospitalCreate(
            name=row.name,
            address=row.address,
            phone=row.phone,
            creation_batch_id=batch.batch_id,
        )

        async def send_post() -> HospitalResponse:
            async with semaphore:
                async with in_flight_cond:
                    in_flight_by_key[key] += 1
                try:
                    return await self._client.create_hospital_once(payload)
                finally:
                    async with in_flight_cond:
                        in_flight_by_key[key] -= 1
                        in_flight_cond.notify_all()

        async def reconcile_row() -> HospitalResponse | None:
            # Wait for sibling POSTs with the exact same identity key to settle so
            # duplicate rows in one CSV never claim each other's in-flight record.
            async with in_flight_cond:
                while in_flight_by_key[key] > 0:
                    await in_flight_cond.wait()

            existing = await self._client.get_batch_hospitals(batch.batch_id)
            async with batch.reconcile_lock:
                claimed_ids = {
                    r.hospital_id for r in batch.rows if r.hospital_id is not None
                }
                for hospital in existing:
                    if hospital.id in claimed_ids:
                        continue
                    candidate_key = hospital_identity_key(
                        hospital.name, hospital.address, hospital.phone
                    )
                    if candidate_key == key:
                        row.hospital_id = hospital.id
                        row.status = HospitalRowStatus.CREATED_PENDING_ACTIVATION
                        row.error = None
                        return hospital
            return None

        try:
            created = await self._client.create_hospital(
                payload,
                reconcile_fn=reconcile_row,
                post_fn=send_post,
            )
        except UpstreamError as exc:
            row.status = HospitalRowStatus.FAILED
            row.error = exc.message
            return

        async with batch.reconcile_lock:
            row.hospital_id = created.id
            row.status = HospitalRowStatus.CREATED_PENDING_ACTIVATION
            row.error = None

    async def _finalize_batch_activation(self, batch: BatchRecord) -> None:
        all_created = all(r.hospital_id is not None for r in batch.rows)
        if not all_created:
            batch.batch_activated = False
            for row in batch.rows:
                if row.hospital_id is not None:
                    row.status = HospitalRowStatus.CREATED_PENDING_ACTIVATION
            return

        if batch.batch_activated:
            for row in batch.rows:
                row.status = HospitalRowStatus.CREATED_AND_ACTIVATED
            return

        try:
            await self._client.activate_batch(batch.batch_id)
        except UpstreamError as exc:
            batch.batch_activated = False
            batch.activation_error = f"Batch activation failed: {exc.message}"
            for row in batch.rows:
                row.status = HospitalRowStatus.CREATED_PENDING_ACTIVATION
            return

        batch.batch_activated = True
        batch.activation_error = None
        for row in batch.rows:
            row.status = HospitalRowStatus.CREATED_AND_ACTIVATED
