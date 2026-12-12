import csv
import io
from dataclasses import dataclass

from fastapi import UploadFile

from app.config import Settings
from app.schemas.bulk import BulkValidationResponse, HospitalCSVRow, ValidationRowError

ALLOWED_CONTENT_TYPES = {
    "text/csv",
    "application/csv",
    "application/vnd.ms-excel",
    "text/plain",
    "application/octet-stream",
}
REQUIRED_COLUMNS = {"name", "address"}
ALLOWED_COLUMNS = {"name", "address", "phone"}


class FileUploadError(Exception):
    """Raised when an uploaded file fails transport/file-level checks."""

    def __init__(self, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class CSVValidationError(Exception):
    """Raised when CSV content fails header, row count, or field validation."""

    def __init__(self, validation: BulkValidationResponse) -> None:
        super().__init__("CSV validation failed")
        self.validation = validation


@dataclass
class ParsedCSV:
    """Result of parsing and validating an uploaded CSV file."""

    rows: list[HospitalCSVRow]
    validation: BulkValidationResponse


async def read_validated_upload(file: UploadFile, settings: Settings) -> bytes:
    """Validate file type and size, then return raw file bytes."""
    filename = (file.filename or "").strip()
    content_type = (file.content_type or "").split(";")[0].strip().lower()

    if filename:
        if not filename.lower().endswith(".csv"):
            raise FileUploadError(
                "Invalid file type: expected a .csv file",
                status_code=415,
            )
        if content_type and content_type not in ALLOWED_CONTENT_TYPES:
            raise FileUploadError(
                f"Unsupported content type '{content_type}': expected text/csv",
                status_code=415,
            )
    elif content_type not in {"text/csv", "application/csv"}:
        raise FileUploadError(
            "Invalid file upload: filename must end with .csv or content-type must be text/csv",
            status_code=415,
        )

    chunks: list[bytes] = []
    total_bytes = 0
    while True:
        chunk = await file.read(65_536)
        if not chunk:
            break
        total_bytes += len(chunk)
        if total_bytes > settings.max_upload_bytes:
            raise FileUploadError(
                f"File exceeds maximum allowed size of {settings.max_upload_bytes} bytes",
                status_code=413,
            )
        chunks.append(chunk)

    return b"".join(chunks)


def parse_and_validate_csv(raw_bytes: bytes, max_rows: int) -> ParsedCSV:
    """Decode, parse, and validate all CSV rows before any upstream calls."""
    if not raw_bytes:
        return ParsedCSV(
            rows=[],
            validation=BulkValidationResponse(
                valid=False,
                total_rows=0,
                valid_rows=0,
                invalid_rows=0,
                errors=[ValidationRowError(row=0, error="CSV file is empty")],
            ),
        )

    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise FileUploadError(
            f"Invalid file encoding: expected UTF-8 ({exc.reason})",
            status_code=400,
        ) from exc

    if "\x00" in text:
        raise FileUploadError(
            "Invalid CSV content: file contains NUL bytes",
            status_code=400,
        )

    if not text.strip():
        return ParsedCSV(
            rows=[],
            validation=BulkValidationResponse(
                valid=False,
                total_rows=0,
                valid_rows=0,
                invalid_rows=0,
                errors=[ValidationRowError(row=0, error="CSV file is empty")],
            ),
        )

    try:
        reader = csv.reader(io.StringIO(text, newline=""))
        all_records = list(reader)
    except csv.Error as exc:
        raise FileUploadError(f"Malformed CSV syntax: {exc}", status_code=400) from exc

    if not all_records:
        return ParsedCSV(
            rows=[],
            validation=BulkValidationResponse(
                valid=False,
                total_rows=0,
                valid_rows=0,
                invalid_rows=0,
                errors=[ValidationRowError(row=0, error="CSV file is empty")],
            ),
        )

    header = [col.strip() for col in all_records[0]]
    header_errors = _validate_header(header)
    if header_errors:
        return ParsedCSV(
            rows=[],
            validation=BulkValidationResponse(
                valid=False,
                total_rows=max(0, len(all_records) - 1),
                valid_rows=0,
                invalid_rows=max(0, len(all_records) - 1),
                errors=header_errors,
            ),
        )

    data_records = all_records[1:]
    if not data_records:
        return ParsedCSV(
            rows=[],
            validation=BulkValidationResponse(
                valid=False,
                total_rows=0,
                valid_rows=0,
                invalid_rows=0,
                errors=[ValidationRowError(row=0, error="CSV file contains no data rows")],
            ),
        )

    col_index = {name: idx for idx, name in enumerate(header)}
    expected_col_count = len(header)
    errors: list[ValidationRowError] = []
    valid_rows: list[HospitalCSVRow] = []
    invalid_row_count = 0

    for idx, record in enumerate(data_records, start=1):
        row_errors: list[ValidationRowError] = []

        if len(record) < expected_col_count:
            row_errors.append(
                ValidationRowError(
                    row=idx,
                    error=(
                        f"Missing columns: expected {expected_col_count}, got {len(record)}"
                    ),
                )
            )
        elif len(record) > expected_col_count:
            row_errors.append(
                ValidationRowError(
                    row=idx,
                    error=(
                        f"Extra columns: expected {expected_col_count}, got {len(record)}"
                    ),
                )
            )
        else:
            name = record[col_index["name"]].strip()
            address = record[col_index["address"]].strip()
            phone_raw = record[col_index["phone"]].strip() if "phone" in col_index else ""
            phone = phone_raw or None

            if not name:
                row_errors.append(
                    ValidationRowError(
                        row=idx,
                        field="name",
                        error="Required field 'name' cannot be blank",
                    )
                )
            if not address:
                row_errors.append(
                    ValidationRowError(
                        row=idx,
                        field="address",
                        error="Required field 'address' cannot be blank",
                    )
                )

            if not row_errors:
                valid_rows.append(
                    HospitalCSVRow(row=idx, name=name, address=address, phone=phone)
                )

        if row_errors:
            invalid_row_count += 1
            errors.extend(row_errors)

    total_rows = len(data_records)
    if total_rows > max_rows:
        errors.append(
            ValidationRowError(
                row=max_rows + 1,
                error=f"CSV exceeds maximum of {max_rows} data rows (got {total_rows})",
            )
        )

    validation = BulkValidationResponse(
        valid=len(errors) == 0,
        total_rows=total_rows,
        valid_rows=len(valid_rows),
        invalid_rows=invalid_row_count,
        errors=errors,
    )
    return ParsedCSV(rows=valid_rows if validation.valid else [], validation=validation)


def _validate_header(header: list[str]) -> list[ValidationRowError]:
    errors: list[ValidationRowError] = []
    if not header or all(col == "" for col in header):
        return [ValidationRowError(row=0, error="CSV header row is empty")]

    if len(header) != len(set(header)):
        errors.append(ValidationRowError(row=0, error="CSV header contains duplicate columns"))

    header_set = set(header)
    missing = sorted(REQUIRED_COLUMNS - header_set)
    if missing:
        errors.append(
            ValidationRowError(
                row=0,
                error=f"Missing required header column(s): {', '.join(missing)}",
            )
        )

    extra = sorted(header_set - ALLOWED_COLUMNS)
    if extra:
        errors.append(
            ValidationRowError(
                row=0,
                error=f"Unexpected header column(s): {', '.join(extra)}",
            )
        )

    return errors
