"""M1 failure and cleanup behavior exposed through the HTTP boundary."""

from __future__ import annotations

import hashlib

from httpx import AsyncClient


async def test_failed_upload_is_wiped_and_can_be_retried(
    client: AsyncClient,
    auth: dict[str, str],
) -> None:
    body = {
        "mode": "i2v",
        "prompt": "private",
        "width": 768,
        "height": 768,
        "duration_seconds": 5,
        "steps": 20,
        "seed": 1,
        "audio": False,
    }
    created = await client.post(
        "/v1/jobs",
        headers={**auth, "Idempotency-Key": "retry-upload"},
        json=body,
    )
    job_id = created.json()["job_id"]
    asset_id = created.json()["assets"][0]["asset_id"]
    payload = b"private-image"
    failed = await client.put(
        f"/v1/jobs/{job_id}/assets/{asset_id}",
        headers={
            **auth,
            "Content-Type": "application/octet-stream",
            "X-Content-SHA256": "0" * 64,
        },
        content=payload,
    )
    assert failed.status_code == 400
    assert failed.json()["error"]["code"] == "ASSET_HASH_MISMATCH"
    assert (await client.get(f"/v1/jobs/{job_id}", headers=auth)).json()[
        "state"
    ] == "CREATED"

    retried = await client.put(
        f"/v1/jobs/{job_id}/assets/{asset_id}",
        headers={
            **auth,
            "Content-Type": "application/octet-stream",
            "X-Content-SHA256": hashlib.sha256(payload).hexdigest(),
        },
        content=payload,
    )
    assert retried.status_code == 200


async def test_missing_auth_and_unknown_route_use_stable_sanitized_envelope(
    client: AsyncClient,
) -> None:
    unauthenticated = await client.post(
        "/v1/jobs",
        json={"prompt": "must-not-be-validated-before-auth"},
    )
    assert unauthenticated.status_code == 401
    assert unauthenticated.json()["error"]["code"] == "AUTH_REQUIRED"
    assert "must-not" not in unauthenticated.text

    unknown = await client.get("/server/private/path")
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "ROUTE_NOT_FOUND"
    assert unknown.headers["cache-control"] == "no-store"

