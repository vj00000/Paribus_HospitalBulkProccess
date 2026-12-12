import io

import pytest
from starlette.datastructures import Headers, UploadFile

from app.config import Settings
from app.services.csv_parser import (
    FileUploadError,
    parse_and_validate_csv,
    read_validated_upload,
)


def test_parse_valid_csv_with_bom_and_optional_phone() -> None:
    csv_bytes = (
        "\ufeffname,address,phone\n"
        "General Hospital,123 Main St,555-1234\n"
        "Mercy Clinic,456 Oak Ave,\n"
    ).encode("utf-8")

    parsed = parse_and_validate_csv(csv_bytes, max_rows=20)
    assert parsed.validation.valid is True
    assert parsed.validation.total_rows == 2
    assert parsed.validation.valid_rows == 2
    assert parsed.validation.invalid_rows == 0
    assert parsed.rows[0].name == "General Hospital"
    assert parsed.rows[0].phone == "555-1234"
    assert parsed.rows[1].name == "Mercy Clinic"
    assert parsed.rows[1].phone is None


def test_parse_valid_csv_without_phone_header() -> None:
    csv_bytes = b"name,address\nCity Hospital,100 Pine Rd\n"
    parsed = parse_and_validate_csv(csv_bytes, max_rows=20)
    assert parsed.validation.valid is True
    assert parsed.rows[0].phone is None


def test_parse_empty_and_header_only_csv() -> None:
    empty = parse_and_validate_csv(b"", max_rows=20)
    assert empty.validation.valid is False
    assert "empty" in empty.validation.errors[0].error.lower()

    header_only = parse_and_validate_csv(b"name,address,phone\n", max_rows=20)
    assert header_only.validation.valid is False
    assert "no data rows" in header_only.validation.errors[0].error.lower()


def test_parse_bad_encoding_raises_file_upload_error() -> None:
    with pytest.raises(FileUploadError) as exc_info:
        parse_and_validate_csv(b"\xff\xfe\x00\x00", max_rows=20)
    assert exc_info.value.status_code == 400


def test_parse_missing_and_extra_header_columns() -> None:
    missing = parse_and_validate_csv(b"name,phone\nA,555\n", max_rows=20)
    assert missing.validation.valid is False
    assert "address" in missing.validation.errors[0].error

    extra = parse_and_validate_csv(b"name,address,phone,notes\nA,B,C,D\n", max_rows=20)
    assert extra.validation.valid is False
    assert "notes" in extra.validation.errors[0].error


def test_parse_row_level_column_and_blank_field_errors() -> None:
    csv_bytes = (
        b"name,address,phone\n"
        b"Valid Hospital,100 Main,555\n"
        b",200 Side,555\n"
        b"No Address,   ,\n"
        b"Too Few,100\n"
        b"Too Many,100,555,extra\n"
    )
    parsed = parse_and_validate_csv(csv_bytes, max_rows=20)
    assert parsed.validation.valid is False
    assert parsed.validation.total_rows == 5
    assert parsed.validation.valid_rows == 1
    assert parsed.validation.invalid_rows == 4
    rows_with_errors = {err.row for err in parsed.validation.errors}
    assert rows_with_errors == {2, 3, 4, 5}


def test_parse_rejects_more_than_20_rows() -> None:
    lines = ["name,address,phone"]
    for idx in range(1, 22):
        lines.append(f"Hospital {idx},{idx} Main St,555-{idx:04d}")
    parsed = parse_and_validate_csv("\n".join(lines).encode("utf-8"), max_rows=20)
    assert parsed.validation.valid is False
    assert parsed.validation.total_rows == 21
    assert any("maximum of 20" in err.error for err in parsed.validation.errors)


async def test_read_validated_upload_rejects_wrong_type_and_oversized() -> None:
    settings = Settings(max_upload_bytes=16)

    wrong_ext = UploadFile(
        file=io.BytesIO(b"name,address\nA,B\n"),
        filename="hospitals.txt",
        headers=Headers({"content-type": "text/plain"}),
    )
    with pytest.raises(FileUploadError) as exc_ext:
        await read_validated_upload(wrong_ext, settings)
    assert exc_ext.value.status_code == 415

    wrong_mime = UploadFile(
        file=io.BytesIO(b"{}"),
        filename="hospitals.csv",
        headers=Headers({"content-type": "application/json"}),
    )
    with pytest.raises(FileUploadError) as exc_mime:
        await read_validated_upload(wrong_mime, settings)
    assert exc_mime.value.status_code == 415

    oversized = UploadFile(
        file=io.BytesIO(b"name,address\n" + b"x" * 30),
        filename="hospitals.csv",
        headers=Headers({"content-type": "text/csv"}),
    )
    with pytest.raises(FileUploadError) as exc_size:
        await read_validated_upload(oversized, settings)
    assert exc_size.value.status_code == 413
