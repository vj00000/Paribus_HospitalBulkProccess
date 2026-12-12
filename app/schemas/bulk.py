from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, Field


class HospitalRowStatus(StrEnum):
    """Processing status for a single hospital row in a bulk batch."""

    PENDING = "pending"
    CREATED_PENDING_ACTIVATION = "created_pending_activation"
    CREATED_AND_ACTIVATED = "created_and_activated"
    FAILED = "failed"


class HospitalCSVRow(BaseModel):
    """Validated CSV row representing a hospital to create."""

    row: int
    name: str
    address: str
    phone: str | None = None


class HospitalResult(BaseModel):
    """Per-row processing outcome included in bulk batch responses."""

    row: int
    hospital_id: int | None = None
    name: str
    status: HospitalRowStatus
    error: str | None = None


class BulkBatchResponse(BaseModel):
    """Response payload for bulk creation, progress polling, and resume."""

    batch_id: UUID
    total_hospitals: int
    processed_hospitals: int
    failed_hospitals: int
    processing_time_seconds: float
    batch_activated: bool
    error: str | None = None
    hospitals: list[HospitalResult]


class BulkAcceptedResponse(BaseModel):
    """202 Accepted payload when ?background=true is requested."""

    batch_id: UUID
    status: str = "processing"
    total_hospitals: int
    message: str = "Batch accepted for background processing"


class ValidationRowError(BaseModel):
    """Validation failure for a specific CSV row or file-level structure."""

    row: int
    field: str | None = None
    error: str


class BulkValidationResponse(BaseModel):
    """Response payload for POST /hospitals/bulk/validate."""

    valid: bool
    total_rows: int
    valid_rows: int
    invalid_rows: int
    errors: list[ValidationRowError] = Field(default_factory=list)


class HealthResponse(BaseModel):
    """Service health response."""

    status: str = "ok"
    upstream_url: str
