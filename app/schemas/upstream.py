from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class HospitalCreate(BaseModel):
    """Request payload for POST /hospitals/ on the upstream Hospital Directory API."""

    name: str = Field(min_length=1)
    address: str = Field(min_length=1)
    phone: str | None = None
    creation_batch_id: UUID | None = None


class HospitalResponse(BaseModel):
    """Hospital model returned by the upstream Hospital Directory API."""

    id: int
    name: str
    address: str
    phone: str | None = None
    creation_batch_id: UUID | None = None
    active: bool = True
    created_at: datetime | None = None
