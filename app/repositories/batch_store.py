import asyncio
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from uuid import UUID

from app.schemas.bulk import BulkBatchResponse, HospitalResult, HospitalRowStatus


@dataclass
class BatchRowRecord:
    """Mutable per-row state tracked within a batch."""

    row: int
    name: str
    address: str
    phone: str | None
    hospital_id: int | None = None
    status: HospitalRowStatus = HospitalRowStatus.PENDING
    error: str | None = None


@dataclass
class BatchRecord:
    """Mutable state for a bulk hospital processing batch."""

    batch_id: UUID
    rows: list[BatchRowRecord]
    batch_activated: bool = False
    activation_error: str | None = None
    accumulated_seconds: float = 0.0
    in_progress: bool = False
    started_at: float | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    reconcile_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def current_processing_seconds(self) -> float:
        if self.in_progress and self.started_at is not None:
            return round(self.accumulated_seconds + (time.monotonic() - self.started_at), 3)
        return round(self.accumulated_seconds, 3)

    def to_response(self) -> BulkBatchResponse:
        processed = sum(
            1
            for r in self.rows
            if r.status
            in {
                HospitalRowStatus.CREATED_PENDING_ACTIVATION,
                HospitalRowStatus.CREATED_AND_ACTIVATED,
            }
        )
        failed = sum(1 for r in self.rows if r.status == HospitalRowStatus.FAILED)
        return BulkBatchResponse(
            batch_id=self.batch_id,
            total_hospitals=len(self.rows),
            processed_hospitals=processed,
            failed_hospitals=failed,
            processing_time_seconds=self.current_processing_seconds(),
            batch_activated=self.batch_activated,
            error=self.activation_error,
            hospitals=[
                HospitalResult(
                    row=r.row,
                    hospital_id=r.hospital_id,
                    name=r.name,
                    status=r.status,
                    error=r.error,
                )
                for r in self.rows
            ],
        )


class BatchRepository(ABC):
    """Persistence interface for bulk batch records."""

    @abstractmethod
    async def create(self, batch: BatchRecord) -> None:
        """Persist a new batch record."""

    @abstractmethod
    async def get(self, batch_id: UUID) -> BatchRecord | None:
        """Retrieve a batch record by ID."""

    @abstractmethod
    async def save(self, batch: BatchRecord) -> None:
        """Update an existing batch record."""


class InMemoryBatchRepository(BatchRepository):
    """In-memory batch store suitable for single-worker deployments."""

    def __init__(self) -> None:
        self._batches: dict[UUID, BatchRecord] = {}

    async def create(self, batch: BatchRecord) -> None:
        self._batches[batch.batch_id] = batch

    async def get(self, batch_id: UUID) -> BatchRecord | None:
        return self._batches.get(batch_id)

    async def save(self, batch: BatchRecord) -> None:
        self._batches[batch.batch_id] = batch
