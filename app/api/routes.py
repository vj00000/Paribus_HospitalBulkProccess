from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response

from app.config import Settings
from app.schemas.bulk import (
    BulkAcceptedResponse,
    BulkBatchResponse,
    BulkValidationResponse,
    HealthResponse,
)
from app.services.bulk_processor import (
    BatchConflictError,
    BatchNotFoundError,
    BulkProcessor,
)
from app.services.csv_parser import (
    FileUploadError,
    parse_and_validate_csv,
    read_validated_upload,
)

router = APIRouter()
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
SAMPLE_CSV_CONTENT = (
    "name,address,phone\n"
    "General Hospital,123 Main St,555-0101\n"
    "Mercy Medical Center,456 Oak Ave,555-0102\n"
    "St. Jude Clinic,789 Pine Rd,\n"
    "Northside Urgent Care,321 Elm Blvd,555-0104\n"
    "Valley Community Hospital,654 Maple Ln,555-0105\n"
)


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def index() -> HTMLResponse:
    """Serve the simple browser UI for CSV validation, upload, polling, and resume."""
    return HTMLResponse(content=(STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@router.get("/sample.csv", include_in_schema=False)
async def download_sample_csv() -> Response:
    """Download a sample CSV file matching the expected bulk upload format."""
    return Response(
        content=SAMPLE_CSV_CONTENT,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="sample_hospitals.csv"'},
    )


def get_app_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_bulk_processor(request: Request) -> BulkProcessor:
    return request.app.state.bulk_processor


SettingsDep = Annotated[Settings, Depends(get_app_settings)]
ProcessorDep = Annotated[BulkProcessor, Depends(get_bulk_processor)]


@router.get("/health", response_model=HealthResponse, tags=["health"])
async def health(settings: SettingsDep) -> HealthResponse:
    """Service liveness and configuration check."""
    return HealthResponse(status="ok", upstream_url=settings.upstream_base_url)


@router.post(
    "/hospitals/bulk/validate",
    response_model=BulkValidationResponse,
    tags=["hospitals"],
)
async def validate_bulk_csv(
    file: Annotated[UploadFile, File(...)],
    settings: SettingsDep,
) -> BulkValidationResponse:
    """Validate an uploaded CSV file and return per-row errors without calling upstream."""
    try:
        raw_bytes = await read_validated_upload(file, settings)
        parsed = parse_and_validate_csv(raw_bytes, settings.max_csv_rows)
    except FileUploadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    return parsed.validation


@router.post(
    "/hospitals/bulk",
    response_model=BulkBatchResponse,
    responses={
        200: {"model": BulkBatchResponse},
        202: {"model": BulkAcceptedResponse},
    },
    tags=["hospitals"],
)
async def bulk_create_hospitals(
    file: Annotated[UploadFile, File(...)],
    settings: SettingsDep,
    processor: ProcessorDep,
    background: Annotated[bool, Query()] = False,
) -> BulkBatchResponse | JSONResponse:
    """Upload a CSV of hospitals, create them in a batch, and activate on full success."""
    try:
        raw_bytes = await read_validated_upload(file, settings)
        parsed = parse_and_validate_csv(raw_bytes, settings.max_csv_rows)
    except FileUploadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    if not parsed.validation.valid:
        raise HTTPException(
            status_code=422,
            detail=parsed.validation.model_dump(mode="json"),
        )

    result = await processor.start_batch(parsed.rows, background=background)
    if isinstance(result, BulkAcceptedResponse):
        return JSONResponse(status_code=202, content=result.model_dump(mode="json"))
    return result


@router.get(
    "/hospitals/bulk/{batch_id}",
    response_model=BulkBatchResponse,
    tags=["hospitals"],
)
async def get_bulk_batch_status(
    batch_id: UUID,
    processor: ProcessorDep,
) -> BulkBatchResponse:
    """Poll progress and results for a bulk batch."""
    try:
        return await processor.get_batch(batch_id)
    except BatchNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post(
    "/hospitals/bulk/{batch_id}/resume",
    response_model=BulkBatchResponse,
    tags=["hospitals"],
)
async def resume_bulk_batch(
    batch_id: UUID,
    processor: ProcessorDep,
) -> BulkBatchResponse:
    """Retry unfinished rows (or activation) for a partially failed batch."""
    try:
        return await processor.resume_batch(batch_id)
    except BatchNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except BatchConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
