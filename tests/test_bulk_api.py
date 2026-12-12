import asyncio
import json
import uuid

import httpx
import respx

from app.schemas.bulk import HospitalRowStatus


def _csv_file(
    content: bytes | str,
    *,
    filename: str = "hospitals.csv",
    content_type: str = "text/csv",
) -> dict[str, tuple[str, bytes, str]]:
    raw = content.encode("utf-8") if isinstance(content, str) else content
    return {"file": (filename, raw, content_type)}


async def test_health_endpoint(api_client: httpx.AsyncClient) -> None:
    response = await api_client.get("/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "upstream_url": "https://upstream.test",
    }


@respx.mock
async def test_bulk_create_success_with_bom_and_optional_phone(
    api_client: httpx.AsyncClient,
) -> None:
    created_payloads: list[dict] = []
    next_id = 100

    def create_handler(request: httpx.Request) -> httpx.Response:
        nonlocal next_id
        body = json.loads(request.content)
        created_payloads.append(body)
        next_id += 1
        return httpx.Response(
            200,
            json={
                "id": next_id,
                "name": body["name"],
                "address": body["address"],
                "phone": body.get("phone"),
                "creation_batch_id": body.get("creation_batch_id"),
                "active": False,
            },
        )

    post_route = respx.post("https://upstream.test/hospitals/").mock(side_effect=create_handler)
    activate_route = respx.patch(
        url__regex=r"https://upstream\.test/hospitals/batch/.+/activate"
    ).mock(return_value=httpx.Response(200, json={"activated": True}))
    delete_route = respx.delete(
        url__regex=r"https://upstream\.test/hospitals/batch/.+"
    ).mock(return_value=httpx.Response(200, json={}))

    csv_content = (
        "\ufeffname,address,phone\n"
        "General Hospital,123 Main St,555-0101\n"
        "Mercy Clinic,456 Oak Ave,\n"
    )
    response = await api_client.post("/hospitals/bulk", files=_csv_file(csv_content))

    assert response.status_code == 200
    data = response.json()
    batch_id = data["batch_id"]
    assert uuid.UUID(batch_id)
    assert data["total_hospitals"] == 2
    assert data["processed_hospitals"] == 2
    assert data["failed_hospitals"] == 0
    assert data["batch_activated"] is True
    assert data["processing_time_seconds"] >= 0
    assert [h["status"] for h in data["hospitals"]] == [
        HospitalRowStatus.CREATED_AND_ACTIVATED,
        HospitalRowStatus.CREATED_AND_ACTIVATED,
    ]
    assert data["hospitals"][0]["hospital_id"] is not None
    assert data["hospitals"][1]["hospital_id"] is not None
    assert all(p["creation_batch_id"] == batch_id for p in created_payloads)
    assert post_route.call_count == 2
    assert activate_route.call_count == 1
    assert delete_route.call_count == 0


@respx.mock
async def test_validate_endpoint_returns_per_row_errors_without_upstream_calls(
    api_client: httpx.AsyncClient,
) -> None:
    post_route = respx.post("https://upstream.test/hospitals/").mock(
        return_value=httpx.Response(200, json={})
    )
    csv_content = (
        "name,address,phone\n"
        "Good Hospital,100 Pine St,555-0100\n"
        ",200 Elm St,555-0101\n"
        "Missing Addr,  ,\n"
        "Extra Col,300 Oak,555,extra\n"
    )
    response = await api_client.post("/hospitals/bulk/validate", files=_csv_file(csv_content))

    assert response.status_code == 200
    data = response.json()
    assert data["valid"] is False
    assert data["total_rows"] == 4
    assert data["valid_rows"] == 1
    assert data["invalid_rows"] == 3
    assert [err["row"] for err in data["errors"]] == [2, 3, 4]
    assert post_route.call_count == 0


@respx.mock
async def test_bulk_rejects_validation_errors_and_21_rows_before_upstream(
    api_client: httpx.AsyncClient,
) -> None:
    post_route = respx.post("https://upstream.test/hospitals/").mock(
        return_value=httpx.Response(200, json={})
    )

    # 21 rows
    rows = ["name,address,phone"] + [f"Hosp {i},{i} St,555-{i:04d}" for i in range(1, 22)]
    resp_21 = await api_client.post("/hospitals/bulk", files=_csv_file("\n".join(rows)))
    assert resp_21.status_code == 422
    assert resp_21.json()["detail"]["total_rows"] == 21

    # Wrong file type
    resp_type = await api_client.post(
        "/hospitals/bulk",
        files=_csv_file(
            "name,address\nA,B\n",
            filename="data.json",
            content_type="application/json",
        ),
    )
    assert resp_type.status_code == 415

    # Oversized file (> 10_240 bytes in test_settings)
    big_csv = "name,address,phone\n" + ("Hospital A,123 Main St,555-0100\n" * 500)
    resp_big = await api_client.post("/hospitals/bulk", files=_csv_file(big_csv))
    assert resp_big.status_code == 413

    # Bad encoding
    resp_enc = await api_client.post("/hospitals/bulk", files=_csv_file(b"\xff\xfe\x00\x00"))
    assert resp_enc.status_code == 400

    # Empty file
    resp_empty = await api_client.post("/hospitals/bulk", files=_csv_file(""))
    assert resp_empty.status_code == 422

    # Missing header column
    resp_header = await api_client.post("/hospitals/bulk", files=_csv_file("name,phone\nA,555\n"))
    assert resp_header.status_code == 422

    assert post_route.call_count == 0


@respx.mock
async def test_partial_failure_does_not_cancel_others_or_activate_or_delete(
    api_client: httpx.AsyncClient,
) -> None:
    def create_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["name"] == "Bad Hospital":
            return httpx.Response(422, json={"detail": [{"msg": "invalid address"}]})
        return httpx.Response(
            200,
            json={
                "id": 200 if body["name"] == "First Hospital" else 202,
                "name": body["name"],
                "address": body["address"],
                "phone": body.get("phone"),
                "creation_batch_id": body.get("creation_batch_id"),
                "active": False,
            },
        )

    post_route = respx.post("https://upstream.test/hospitals/").mock(side_effect=create_handler)
    activate_route = respx.patch(
        url__regex=r"https://upstream\.test/hospitals/batch/.+/activate"
    ).mock(return_value=httpx.Response(200, json={}))
    delete_route = respx.delete(
        url__regex=r"https://upstream\.test/hospitals/batch/.+"
    ).mock(return_value=httpx.Response(200, json={}))

    csv_content = (
        "name,address,phone\n"
        "First Hospital,100 Main,555-0001\n"
        "Bad Hospital,200 Bad,555-0002\n"
        "Third Hospital,300 Good,555-0003\n"
    )
    response = await api_client.post("/hospitals/bulk", files=_csv_file(csv_content))

    assert response.status_code == 200
    data = response.json()
    assert data["total_hospitals"] == 3
    assert data["processed_hospitals"] == 2
    assert data["failed_hospitals"] == 1
    assert data["batch_activated"] is False
    assert data["hospitals"][0]["status"] == HospitalRowStatus.CREATED_PENDING_ACTIVATION
    assert data["hospitals"][0]["hospital_id"] == 200
    assert data["hospitals"][1]["status"] == HospitalRowStatus.FAILED
    assert data["hospitals"][1]["hospital_id"] is None
    assert "422" in data["hospitals"][1]["error"]
    assert data["hospitals"][2]["status"] == HospitalRowStatus.CREATED_PENDING_ACTIVATION
    assert data["hospitals"][2]["hospital_id"] == 202
    assert post_route.call_count == 3  # 422 was NOT retried
    assert activate_route.call_count == 0
    assert delete_route.call_count == 0


@respx.mock
async def test_timeout_after_successful_create_reconciles_duplicates_correctly(
    api_client: httpx.AsyncClient,
) -> None:
    """Two identical rows: row 1 succeeds, row 2 times out AFTER server persisted both."""
    server_records: list[dict] = []
    next_id = 300

    def create_handler(request: httpx.Request) -> httpx.Response:
        nonlocal next_id
        body = json.loads(request.content)
        next_id += 1
        record = {
            "id": next_id,
            "name": body["name"],
            "address": body["address"],
            "phone": body.get("phone"),
            "creation_batch_id": body.get("creation_batch_id"),
            "active": False,
        }
        server_records.append(record)
        # First POST returns 200; second POST simulates ReadTimeout after DB commit
        if len(server_records) == 2:
            raise httpx.ReadTimeout("upstream timed out after commit")
        return httpx.Response(200, json=record)

    post_route = respx.post("https://upstream.test/hospitals/").mock(side_effect=create_handler)
    batch_get_route = respx.get(
        url__regex=r"https://upstream\.test/hospitals/batch/.+"
    ).mock(side_effect=lambda req: httpx.Response(200, json=server_records))
    activate_route = respx.patch(
        url__regex=r"https://upstream\.test/hospitals/batch/.+/activate"
    ).mock(return_value=httpx.Response(200, json={"activated": True}))

    csv_content = (
        "name,address,phone\n"
        "Mercy Duplicate,100 Twin St,555-9999\n"
        "Mercy Duplicate,100 Twin St,555-9999\n"
    )
    response = await api_client.post("/hospitals/bulk", files=_csv_file(csv_content))

    assert response.status_code == 200
    data = response.json()
    assert data["processed_hospitals"] == 2
    assert data["failed_hospitals"] == 0
    assert data["batch_activated"] is True
    ids = [h["hospital_id"] for h in data["hospitals"]]
    assert ids == [301, 302]  # Distinct IDs claimed; NO 3rd POST created a duplicate!
    assert post_route.call_count == 2
    assert batch_get_route.call_count == 1
    assert activate_route.call_count == 1


@respx.mock
async def test_activation_failure_keeps_records_and_resume_only_activates(
    api_client: httpx.AsyncClient,
) -> None:
    server_records: list[dict] = []
    next_id = 400

    def create_handler(request: httpx.Request) -> httpx.Response:
        nonlocal next_id
        body = json.loads(request.content)
        next_id += 1
        rec = {
            "id": next_id,
            "name": body["name"],
            "address": body["address"],
            "phone": body.get("phone"),
            "creation_batch_id": body.get("creation_batch_id"),
            "active": False,
        }
        server_records.append(rec)
        return httpx.Response(200, json=rec)

    post_route = respx.post("https://upstream.test/hospitals/").mock(side_effect=create_handler)
    batch_get_route = respx.get(
        url__regex=r"https://upstream\.test/hospitals/batch/.+"
    ).mock(side_effect=lambda req: httpx.Response(200, json=server_records))
    # First 3 activation calls fail (initial + 2 retries), then 4th succeeds on resume
    activate_route = respx.patch(
        url__regex=r"https://upstream\.test/hospitals/batch/.+/activate"
    ).mock(
        side_effect=[
            httpx.Response(503, text="unavailable"),
            httpx.Response(503, text="unavailable"),
            httpx.Response(503, text="unavailable"),
            httpx.Response(200, json={"activated": True}),
        ]
    )
    delete_route = respx.delete(
        url__regex=r"https://upstream\.test/hospitals/batch/.+"
    ).mock(return_value=httpx.Response(200, json={}))

    csv_content = "name,address,phone\nAlpha,1 St,555-1\nBeta,2 St,555-2\n"
    initial = await api_client.post("/hospitals/bulk", files=_csv_file(csv_content))
    assert initial.status_code == 200
    init_data = initial.json()
    batch_id = init_data["batch_id"]
    assert init_data["processed_hospitals"] == 2
    assert init_data["failed_hospitals"] == 0
    assert init_data["batch_activated"] is False
    assert init_data["error"] is not None
    assert all(
        h["status"] == HospitalRowStatus.CREATED_PENDING_ACTIVATION
        for h in init_data["hospitals"]
    )
    assert delete_route.call_count == 0

    resumed = await api_client.post(f"/hospitals/bulk/{batch_id}/resume")
    assert resumed.status_code == 200
    res_data = resumed.json()
    assert res_data["batch_activated"] is True
    assert res_data["error"] is None
    assert all(
        h["status"] == HospitalRowStatus.CREATED_AND_ACTIVATED
        for h in res_data["hospitals"]
    )
    assert post_route.call_count == 2  # No extra creates on resume
    assert batch_get_route.call_count == 1
    assert activate_route.call_count == 4


@respx.mock
async def test_resume_retries_only_unfinished_rows_and_reconciles_existing(
    api_client: httpx.AsyncClient,
) -> None:
    server_records: list[dict] = []
    fail_row_2 = True
    next_id = 500

    def create_handler(request: httpx.Request) -> httpx.Response:
        nonlocal next_id
        body = json.loads(request.content)
        if body["name"] == "Flaky Hospital" and fail_row_2:
            return httpx.Response(500, text="temporary outage")
        next_id += 1
        rec = {
            "id": next_id,
            "name": body["name"],
            "address": body["address"],
            "phone": body.get("phone"),
            "creation_batch_id": body.get("creation_batch_id"),
            "active": False,
        }
        server_records.append(rec)
        return httpx.Response(200, json=rec)

    post_route = respx.post("https://upstream.test/hospitals/").mock(side_effect=create_handler)
    respx.get(url__regex=r"https://upstream\.test/hospitals/batch/.+").mock(
        side_effect=lambda req: httpx.Response(200, json=server_records)
    )
    activate_route = respx.patch(
        url__regex=r"https://upstream\.test/hospitals/batch/.+/activate"
    ).mock(return_value=httpx.Response(200, json={"activated": True}))

    csv_content = (
        "name,address,phone\n"
        "Stable One,10 Main,555-10\n"
        "Flaky Hospital,20 Main,555-20\n"
        "Stable Two,30 Main,555-30\n"
    )
    initial = await api_client.post("/hospitals/bulk", files=_csv_file(csv_content))
    init_data = initial.json()
    batch_id = init_data["batch_id"]
    assert init_data["processed_hospitals"] == 2
    assert init_data["failed_hospitals"] == 1
    assert init_data["batch_activated"] is False
    assert activate_route.call_count == 0

    calls_before_resume = post_route.call_count
    fail_row_2 = False

    resumed = await api_client.post(f"/hospitals/bulk/{batch_id}/resume")
    assert resumed.status_code == 200
    res_data = resumed.json()
    assert res_data["processed_hospitals"] == 3
    assert res_data["failed_hospitals"] == 0
    assert res_data["batch_activated"] is True
    assert all(
        h["status"] == HospitalRowStatus.CREATED_AND_ACTIVATED
        for h in res_data["hospitals"]
    )
    # Only the 1 unfinished row was POSTed on resume!
    assert post_route.call_count == calls_before_resume + 1
    assert activate_route.call_count == 1


@respx.mock
async def test_background_mode_polling_and_concurrent_resume_conflict(
    api_client: httpx.AsyncClient,
) -> None:
    gate = asyncio.Event()
    fail_second = True

    async def slow_create(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["name"] == "Slow Hospital" and fail_second:
            await gate.wait()
            return httpx.Response(500, text="still failing")
        if body["name"] == "Slow Hospital":
            await gate.wait()
        return httpx.Response(
            200,
            json={
                "id": 601 if body["name"] == "Fast Hospital" else 602,
                "name": body["name"],
                "address": body["address"],
                "phone": body.get("phone"),
                "creation_batch_id": body.get("creation_batch_id"),
                "active": False,
            },
        )

    respx.post("https://upstream.test/hospitals/").mock(side_effect=slow_create)
    respx.get(url__regex=r"https://upstream\.test/hospitals/batch/.+").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.patch(url__regex=r"https://upstream\.test/hospitals/batch/.+/activate").mock(
        return_value=httpx.Response(200, json={"activated": True})
    )

    csv_content = "name,address,phone\nFast Hospital,1 St,\nSlow Hospital,2 St,\n"
    accepted = await api_client.post(
        "/hospitals/bulk?background=true",
        files=_csv_file(csv_content),
    )
    assert accepted.status_code == 202
    batch_id = accepted.json()["batch_id"]

    # Attempting resume while background job is still running returns 409 Conflict
    conflict_resp = await api_client.post(f"/hospitals/bulk/{batch_id}/resume")
    assert conflict_resp.status_code == 409

    # Let the failing slow row complete so batch finishes with partial failure
    gate.set()
    for _ in range(50):
        poll = await api_client.get(f"/hospitals/bulk/{batch_id}")
        if poll.json()["failed_hospitals"] == 1:
            break
        await asyncio.sleep(0.01)

    poll_data = poll.json()
    assert poll_data["processed_hospitals"] == 1
    assert poll_data["failed_hospitals"] == 1
    assert poll_data["batch_activated"] is False

    # Now test two concurrent resume calls when resume blocks on gate
    gate.clear()
    fail_second = False
    resume_task_1 = asyncio.create_task(api_client.post(f"/hospitals/bulk/{batch_id}/resume"))
    await asyncio.sleep(0.01)
    resume_resp_2 = await api_client.post(f"/hospitals/bulk/{batch_id}/resume")
    assert resume_resp_2.status_code == 409

    gate.set()
    resume_resp_1 = await resume_task_1
    assert resume_resp_1.status_code == 200
    assert resume_resp_1.json()["batch_activated"] is True

    # Unknown batch returns 404
    missing = await api_client.get(f"/hospitals/bulk/{uuid.uuid4()}")
    assert missing.status_code == 404


@respx.mock
async def test_resume_reconciles_row_persisted_upstream_without_recreating(
    api_client: httpx.AsyncClient,
) -> None:
    server_records: list[dict] = []
    next_id = 700
    fail_second = True

    def create_handler(request: httpx.Request) -> httpx.Response:
        nonlocal next_id
        body = json.loads(request.content)
        if body["name"] == "Late Commit" and fail_second:
            # Simulate failure on initial run (e.g. 500)
            return httpx.Response(500, text="error")
        next_id += 1
        rec = {
            "id": next_id,
            "name": body["name"],
            "address": body["address"],
            "phone": body.get("phone"),
            "creation_batch_id": body.get("creation_batch_id"),
            "active": False,
        }
        server_records.append(rec)
        return httpx.Response(200, json=rec)

    post_route = respx.post("https://upstream.test/hospitals/").mock(side_effect=create_handler)
    respx.get(url__regex=r"https://upstream\.test/hospitals/batch/.+").mock(
        side_effect=lambda req: httpx.Response(200, json=server_records)
    )
    activate_route = respx.patch(
        url__regex=r"https://upstream\.test/hospitals/batch/.+/activate"
    ).mock(return_value=httpx.Response(200, json={"activated": True}))

    csv_content = "name,address,phone\nFirst,1 Main,555-1\nLate Commit,2 Main,555-2\n"
    initial = await api_client.post("/hospitals/bulk", files=_csv_file(csv_content))
    batch_id = initial.json()["batch_id"]
    assert initial.json()["failed_hospitals"] == 1

    # Suppose the row actually appeared in upstream batch before resume was invoked
    server_records.append(
        {
            "id": 799,
            "name": "Late Commit",
            "address": "2 Main",
            "phone": "555-2",
            "creation_batch_id": batch_id,
            "active": False,
        }
    )
    calls_before_resume = post_route.call_count
    fail_second = False

    resumed = await api_client.post(f"/hospitals/bulk/{batch_id}/resume")
    assert resumed.status_code == 200
    res_data = resumed.json()
    assert res_data["processed_hospitals"] == 2
    assert res_data["failed_hospitals"] == 0
    assert res_data["batch_activated"] is True
    assert res_data["hospitals"][1]["hospital_id"] == 799
    assert post_route.call_count == calls_before_resume  # Zero new POSTs on resume!
    assert activate_route.call_count == 1


@respx.mock
async def test_concurrency_is_bounded_by_semaphore(
    api_client: httpx.AsyncClient,
) -> None:
    active_calls = 0
    max_observed = 0

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        nonlocal active_calls, max_observed
        active_calls += 1
        max_observed = max(max_observed, active_calls)
        await asyncio.sleep(0.02)
        active_calls -= 1
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": 800,
                "name": body["name"],
                "address": body["address"],
                "phone": body.get("phone"),
                "creation_batch_id": body.get("creation_batch_id"),
                "active": False,
            },
        )

    respx.post("https://upstream.test/hospitals/").mock(side_effect=slow_handler)
    respx.patch(url__regex=r"https://upstream\.test/hospitals/batch/.+/activate").mock(
        return_value=httpx.Response(200, json={"activated": True})
    )

    rows = ["name,address,phone"] + [f"Hospital {i},{i} St,555-{i:04d}" for i in range(1, 11)]
    resp = await api_client.post("/hospitals/bulk", files=_csv_file("\n".join(rows)))

    assert resp.status_code == 200
    assert resp.json()["processed_hospitals"] == 10
    assert max_observed <= 5
    assert max_observed > 1


async def test_ui_and_sample_csv_download(api_client: httpx.AsyncClient) -> None:
    ui_resp = await api_client.get("/")
    assert ui_resp.status_code == 200
    assert "text/html" in ui_resp.headers["content-type"]
    assert "Validate CSV" in ui_resp.text
    assert "Submit Batch" in ui_resp.text
    assert "/sample.csv" in ui_resp.text

    sample_resp = await api_client.get("/sample.csv")
    assert sample_resp.status_code == 200
    assert "text/csv" in sample_resp.headers["content-type"]
    assert "sample_hospitals.csv" in sample_resp.headers["content-disposition"]
    assert sample_resp.text.startswith("name,address,phone\n")

    # Verify the downloaded sample CSV passes our own /validate endpoint
    validate_resp = await api_client.post(
        "/hospitals/bulk/validate",
        files=_csv_file(sample_resp.content),
    )
    assert validate_resp.status_code == 200
    assert validate_resp.json()["valid"] is True
    assert validate_resp.json()["total_rows"] == 5
