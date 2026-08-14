"""HTTP contract and complete Mock Worker lifecycle tests."""

from __future__ import annotations

import asyncio
import base64
import hashlib
from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any

from httpx import ASGITransport, AsyncClient

from app.core.auth import CredentialStore, TokenRecord
from app.core.config import Environment, ResultStorageMode, RuntimeSettings
from app.core.memory_store import ResultBlob
from app.core.memory_pressure import MemorySample
from app.core.result_store import MemoryResultStore, ResultStorageError
from app.main import create_app


CREATE_BODY = {
    "mode": "t2v",
    "prompt": "a private research prompt",
    "width": 768,
    "height": 768,
    "duration_seconds": 5,
    "steps": 20,
    "seed": 7,
    "audio": False,
}


class MutableClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class ToggleDestroyStore(MemoryResultStore):
    def __init__(self) -> None:
        self.fail_destroy = True

    async def destroy(self, resource) -> None:
        if self.fail_destroy:
            raise ResultStorageError("private unlink detail")
        await super().destroy(resource)


class ReadFailureReader:
    def __init__(self, reader) -> None:
        self._reader = reader
        self.size = reader.size
        self.sha256 = reader.sha256
        self.metadata = reader.metadata

    async def iter_chunks(self) -> AsyncIterator[memoryview]:
        raise ResultStorageError("private read detail")
        yield memoryview(b"")  # pragma: no cover - async-generator marker

    def close(self) -> None:
        self._reader.close()


class ReadFailureResource:
    def __init__(self, resource: ResultBlob) -> None:
        self.resource = resource
        self.size = resource.size
        self.sha256 = resource.sha256
        self.metadata: Mapping[str, Any] = resource.metadata

    def open_reader(
        self,
        *,
        touch: Callable[[], None] | None = None,
    ) -> ReadFailureReader:
        return ReadFailureReader(self.resource.open_reader(touch=touch))

    def close_readers(self, reason: str = "result revoked") -> None:
        self.resource.close_readers(reason)


class ReadFailureStore(MemoryResultStore):
    async def seal(self, sink, *, metadata=None, max_readers: int = 4):
        resource = await super().seal(
            sink,
            metadata=metadata,
            max_readers=max_readers,
        )
        return ReadFailureResource(resource)

    async def destroy(self, resource) -> None:
        assert isinstance(resource, ReadFailureResource)
        await super().destroy(resource.resource)


async def _wait_ready(client: AsyncClient, job_id: str, auth: dict[str, str]) -> dict:
    for _ in range(100):
        response = await client.get(f"/v1/jobs/{job_id}", headers=auth)
        assert response.status_code == 200
        body = response.json()
        if body["state"] == "READY":
            return body
        await asyncio.sleep(0.01)
    raise AssertionError("Mock Worker did not publish READY")


async def test_health_is_aggregate_and_capabilities_require_auth(
    client: AsyncClient,
    auth: dict[str, str],
) -> None:
    health = await client.get("/v1/health")
    assert health.status_code == 200
    assert health.json()["workers"] == {"total": 4, "healthy": 4, "busy": 0}
    assert health.json()["memory_pressure"] == "NORMAL"
    assert health.headers["cache-control"] == "no-store"

    denied = await client.get("/v1/capabilities")
    assert denied.status_code == 401
    capabilities = await client.get("/v1/capabilities", headers=auth)
    assert capabilities.status_code == 200
    capability_body = capabilities.json()
    assert capability_body["modes"] == ["t2v", "i2v"]
    assert capability_body["resolutions"] == [{"width": 768, "height": 768}]
    assert capability_body["audio_supported"] is True
    assert capability_body["ready_ttl_seconds"] == 60
    assert capability_body["server_version"] == "0.1.0"
    assert capability_body["limits"] == {
        "max_prompt_utf8_bytes": 32768,
        "max_asset_bytes": 33554432,
        "max_result_bytes": 536870912,
        "max_queue_size": 16,
        "max_owner_submitted_jobs": 8,
        "max_token_running_jobs": 4,
        "max_result_readers": 4,
    }
    assert capability_body["result_storage_mode"] == "memory"


async def test_pressure_restricts_large_asset_and_critical_stops_admission(
    auth: dict[str, str],
) -> None:
    secret = base64.urlsafe_b64encode(b"p" * 32).decode("ascii").rstrip("=")
    credentials = CredentialStore(
        [TokenRecord.from_secret(kid="pressure", owner_id="owner-a", secret=secret)]
    )
    current = {"available": 150 * 1024**3}
    settings = RuntimeSettings(
        environment=Environment.TEST,
        request_rate_capacity=10_000,
        request_rate_refill_per_second=10_000.0,
        memory_minimum_effective_bytes=384 * 1024**3,
        memory_pressure_available_bytes=160 * 1024**3,
        memory_critical_available_bytes=96 * 1024**3,
        memory_emergency_available_bytes=64 * 1024**3,
        memory_recovery_hysteresis_bytes=16 * 1024**3,
        memory_pressure_large_asset_bytes=4,
    )
    app = create_app(
        settings=settings,
        credential_store=credentials,
        memory_sampler=lambda: MemorySample(500 * 1024**3, current["available"]),
    )
    pressure_auth = {"Authorization": f"Bearer h3p.pressure.{secret}"}
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as pressure_client:
            health = await pressure_client.get("/v1/health")
            assert health.json()["status"] == "degraded"
            assert health.json()["memory_pressure"] == "PRESSURE"

            body = dict(CREATE_BODY, mode="i2v")
            created = await pressure_client.post(
                "/v1/jobs",
                headers={**pressure_auth, "Idempotency-Key": "pressure-i2v"},
                json=body,
            )
            assert created.status_code == 201
            asset_id = created.json()["assets"][0]["asset_id"]
            payload = b"large"
            refused = await pressure_client.put(
                f"/v1/jobs/{created.json()['job_id']}/assets/{asset_id}",
                headers={
                    **pressure_auth,
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(len(payload)),
                    "X-Content-SHA256": hashlib.sha256(payload).hexdigest(),
                },
                content=payload,
            )
            assert refused.status_code == 413
            assert refused.json()["error"]["code"] == "ASSET_TOO_LARGE"

            current["available"] = 90 * 1024**3
            await app.state.memory_pressure.run_once()
            stopped = await pressure_client.post(
                "/v1/jobs",
                headers={**pressure_auth, "Idempotency-Key": "critical-create"},
                json=CREATE_BODY,
            )
            assert stopped.status_code == 503
            assert stopped.json()["error"]["code"] == "SERVICE_DRAINING"


async def test_t2v_create_submit_download_ack_complete_lifecycle(
    client: AsyncClient,
    auth: dict[str, str],
) -> None:
    created = await client.post(
        "/v1/jobs",
        headers={**auth, "Idempotency-Key": "t2v-complete"},
        json=CREATE_BODY,
    )
    assert created.status_code == 201
    assert created.headers["cache-control"] == "no-store"
    job_id = created.json()["job_id"]

    replay = await client.post(
        "/v1/jobs",
        headers={**auth, "Idempotency-Key": "t2v-complete"},
        json=CREATE_BODY,
    )
    assert replay.status_code == 200
    assert replay.json()["job_id"] == job_id
    assert replay.headers["idempotency-replayed"] == "true"

    submitted = await client.post(f"/v1/jobs/{job_id}/submit", headers=auth)
    assert submitted.status_code in {200, 202}
    ready = await _wait_ready(client, job_id, auth)
    expected = ready["result"]

    result = await client.get(
        f"/v1/jobs/{job_id}/result",
        headers={**auth, "Range": "bytes=4-9"},
    )
    assert result.status_code == 200
    assert result.headers["content-type"].startswith("video/mp4")
    assert result.headers["cache-control"] == "no-store"
    assert result.headers["accept-ranges"] == "none"
    assert int(result.headers["content-length"]) == len(result.content)
    assert hashlib.sha256(result.content).hexdigest() == result.headers[
        "x-content-sha256"
    ]
    assert result.content[4:8] == b"ftyp"

    mismatch = await client.post(
        f"/v1/jobs/{job_id}/ack",
        headers=auth,
        json={"size_bytes": len(result.content) + 1},
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["error"]["code"] == "ACK_MISMATCH"
    assert (await client.get(f"/v1/jobs/{job_id}", headers=auth)).json()[
        "state"
    ] == "READY"

    acknowledged = await client.post(
        f"/v1/jobs/{job_id}/ack",
        headers=auth,
        json={"size_bytes": expected["size_bytes"]},
    )
    assert acknowledged.status_code == 200
    assert acknowledged.json()["state"] == "PURGED"
    assert (await client.get(f"/v1/jobs/{job_id}", headers=auth)).status_code == 410
    assert (await client.get(f"/v1/jobs/{job_id}/result", headers=auth)).status_code == 410
    assert (await client.post(
        f"/v1/jobs/{job_id}/ack",
        headers=auth,
        json={"size_bytes": 0},
    )).status_code == 200


async def test_persistent_final_mp4_is_deployment_selected_and_lifecycle_deleted(
    tmp_path,
) -> None:
    root = tmp_path / "final-results"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    secret = base64.urlsafe_b64encode(b"p" * 32).decode("ascii").rstrip("=")
    token = f"h3p.persist.{secret}"
    store = CredentialStore(
        [TokenRecord.from_secret(kid="persist", owner_id="owner", secret=secret)]
    )
    app = create_app(
        settings=RuntimeSettings(
            environment=Environment.TEST,
            result_storage_mode=ResultStorageMode.PERSISTENT,
            result_storage_directory=root,
            result_storage_min_free_bytes=0,
            request_rate_capacity=10_000,
            request_rate_refill_per_second=10_000.0,
        ),
        credential_store=store,
    )
    headers = {"Authorization": f"Bearer {token}"}
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://persistent-test",
        ) as persistent_client:
            capabilities = await persistent_client.get(
                "/v1/capabilities", headers=headers
            )
            assert capabilities.json()["result_storage_mode"] == "persistent"

            prohibited = await persistent_client.post(
                "/v1/jobs",
                headers={**headers, "Idempotency-Key": "path-prohibited"},
                json={
                    **CREATE_BODY,
                    "result_storage_mode": "persistent",
                    "result_path": "/private/server/path",
                },
            )
            assert prohibited.status_code == 422
            assert str(root) not in prohibited.text

            created = await persistent_client.post(
                "/v1/jobs",
                headers={**headers, "Idempotency-Key": "persistent-result"},
                json=CREATE_BODY,
            )
            job_id = created.json()["job_id"]
            await persistent_client.post(f"/v1/jobs/{job_id}/submit", headers=headers)
            ready = await _wait_ready(persistent_client, job_id, headers)
            assert ready["result"]["storage_mode"] == "persistent"
            entries = list(root.iterdir())
            assert len(entries) == 1 and entries[0].suffix == ".mp4"
            assert entries[0].stat().st_mode & 0o777 == 0o600
            assert entries[0].name not in str(ready)

            downloaded = await persistent_client.get(
                f"/v1/jobs/{job_id}/result", headers=headers
            )
            assert downloaded.status_code == 200
            assert str(root) not in downloaded.text
            acknowledged = await persistent_client.post(
                f"/v1/jobs/{job_id}/ack",
                headers=headers,
                json={"size_bytes": len(downloaded.content)},
            )
            assert acknowledged.status_code == 200
            assert list(root.iterdir()) == []
    assert list(root.iterdir()) == []


async def test_lazy_ttl_storage_failure_is_stable_507_on_every_job_route() -> None:
    clock = MutableClock()
    result_store = ToggleDestroyStore()
    secret = base64.urlsafe_b64encode(b"l" * 32).decode("ascii").rstrip("=")
    token = f"h3p.lazy.{secret}"
    credentials = CredentialStore(
        [TokenRecord.from_secret(kid="lazy", owner_id="owner", secret=secret)]
    )
    app = create_app(
        settings=RuntimeSettings(
            environment=Environment.TEST,
            result_ttl_seconds=1,
            request_rate_capacity=10_000,
            request_rate_refill_per_second=10_000.0,
        ),
        credential_store=credentials,
        registry_clock=clock,
        result_store=result_store,
    )
    headers = {"Authorization": f"Bearer {token}"}
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://lazy-storage-test",
        ) as lazy_client:
            created = await lazy_client.post(
                "/v1/jobs",
                headers={**headers, "Idempotency-Key": "lazy-storage"},
                json=CREATE_BODY,
            )
            job_id = created.json()["job_id"]
            await lazy_client.post(f"/v1/jobs/{job_id}/submit", headers=headers)
            ready = await _wait_ready(lazy_client, job_id, headers)
            clock.now += 1

            responses = [
                await lazy_client.get(f"/v1/jobs/{job_id}", headers=headers),
                await lazy_client.get(f"/v1/jobs/{job_id}/result", headers=headers),
                await lazy_client.post(f"/v1/jobs/{job_id}/submit", headers=headers),
                await lazy_client.post(
                    f"/v1/jobs/{job_id}/ack",
                    headers=headers,
                    json={"size_bytes": ready["result"]["size_bytes"]},
                ),
                await lazy_client.delete(f"/v1/jobs/{job_id}", headers=headers),
                await lazy_client.get(f"/v1/jobs/{job_id}/events", headers=headers),
                await lazy_client.put(
                    f"/v1/jobs/{job_id}/assets/not-an-asset",
                    headers=headers,
                ),
            ]
            assert {response.status_code for response in responses} == {507}
            assert {
                response.json()["error"]["code"] for response in responses
            } == {"RESULT_STORAGE_FAILED"}
            assert all("private" not in response.text for response in responses)

            # Let the retained handle succeed so lifespan shutdown remains a
            # verified cleanup path rather than relying on process exit.
            result_store.fail_destroy = False
            assert (await app.state.registry.sweep()).results_expired == 1


async def test_stream_read_failure_revokes_ready_and_publishes_failed_state() -> None:
    secret = base64.urlsafe_b64encode(b"r" * 32).decode("ascii").rstrip("=")
    token = f"h3p.readfail.{secret}"
    credentials = CredentialStore(
        [TokenRecord.from_secret(kid="readfail", owner_id="owner", secret=secret)]
    )
    app = create_app(
        settings=RuntimeSettings(
            environment=Environment.TEST,
            request_rate_capacity=10_000,
            request_rate_refill_per_second=10_000.0,
        ),
        credential_store=credentials,
        result_store=ReadFailureStore(),
    )
    headers = {"Authorization": f"Bearer {token}"}
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://read-storage-test",
        ) as read_client:
            created = await read_client.post(
                "/v1/jobs",
                headers={**headers, "Idempotency-Key": "read-storage"},
                json=CREATE_BODY,
            )
            job_id = created.json()["job_id"]
            await read_client.post(f"/v1/jobs/{job_id}/submit", headers=headers)
            ready = await _wait_ready(read_client, job_id, headers)
            assert ready["state"] == "READY"

            # Streaming headers may already be committed when a disk read
            # fails, but the authoritative job must never remain READY.
            await read_client.get(f"/v1/jobs/{job_id}/result", headers=headers)
            failed = await read_client.get(f"/v1/jobs/{job_id}", headers=headers)
            assert failed.status_code == 200
            assert failed.json()["state"] == "FAILED"
            assert failed.json()["error"]["code"] == "RESULT_STORAGE_FAILED"
            ack = await read_client.post(
                f"/v1/jobs/{job_id}/ack",
                headers=headers,
                json={"size_bytes": ready["result"]["size_bytes"]},
            )
            assert ack.status_code == 409
            assert ack.json()["error"]["code"] == "JOB_NOT_READY"
async def test_i2v_raw_upload_and_explicit_submit(
    client: AsyncClient,
    auth: dict[str, str],
) -> None:
    body = {**CREATE_BODY, "mode": "i2v"}
    created = await client.post(
        "/v1/jobs",
        headers={**auth, "Idempotency-Key": "i2v-upload"},
        json=body,
    )
    assert created.status_code == 201
    job_id = created.json()["job_id"]
    asset_id = created.json()["assets"][0]["asset_id"]

    incomplete = await client.post(f"/v1/jobs/{job_id}/submit", headers=auth)
    assert incomplete.status_code == 409
    assert incomplete.json()["error"]["code"] == "ASSET_INCOMPLETE"

    payload = b"private-image-content"
    uploaded = await client.put(
        f"/v1/jobs/{job_id}/assets/{asset_id}",
        headers={
            **auth,
            "Content-Type": "application/octet-stream",
            "X-Content-SHA256": hashlib.sha256(payload).hexdigest(),
        },
        content=payload,
    )
    assert uploaded.status_code == 200
    assert uploaded.json()["job_state"] == "CREATED"
    assert uploaded.headers["cache-control"] == "no-store"

    repeated_upload = await client.put(
        f"/v1/jobs/{job_id}/assets/{asset_id}",
        headers={
            **auth,
            "Content-Type": "application/octet-stream",
            "X-Content-SHA256": hashlib.sha256(payload).hexdigest(),
        },
        content=payload,
    )
    assert repeated_upload.status_code == 409
    assert repeated_upload.json()["error"]["code"] == "ASSET_ALREADY_VERIFIED"
    assert (await client.post(f"/v1/jobs/{job_id}/submit", headers=auth)).status_code in {
        200,
        202,
    }
    assert (await _wait_ready(client, job_id, auth))["state"] == "READY"


async def test_submit_rejects_workflow_or_any_other_body(
    client: AsyncClient,
    auth: dict[str, str],
) -> None:
    created = await client.post(
        "/v1/jobs",
        headers={**auth, "Idempotency-Key": "reject-workflow"},
        json=CREATE_BODY,
    )
    job_id = created.json()["job_id"]
    rejected = await client.post(
        f"/v1/jobs/{job_id}/submit",
        headers=auth,
        json={"workflow": {"class_type": "SaveVideo", "path": "/private"}},
    )
    assert rejected.status_code == 422
    assert rejected.json()["error"]["code"] == "INVALID_ARGUMENT"
    assert (await client.get(f"/v1/jobs/{job_id}", headers=auth)).json()[
        "state"
    ] == "CREATED"


async def test_unknown_and_cross_owner_objects_are_indistinguishable(
    client: AsyncClient,
    auth: dict[str, str],
    other_auth: dict[str, str],
) -> None:
    created = await client.post(
        "/v1/jobs",
        headers={**auth, "Idempotency-Key": "ownership"},
        json=CREATE_BODY,
    )
    job_id = created.json()["job_id"]

    unknown = await client.get("/v1/jobs/does-not-exist", headers=other_auth)
    cross_owner = await client.get(f"/v1/jobs/{job_id}", headers=other_auth)
    assert unknown.status_code == cross_owner.status_code == 404
    assert unknown.json()["error"]["code"] == cross_owner.json()["error"]["code"]

    malformed_ack = await client.post(
        f"/v1/jobs/{job_id}/ack",
        headers=other_auth,
        content=b"this is not json",
    )
    assert malformed_ack.status_code == 404


async def test_delete_is_idempotent_and_no_docs_are_exposed(
    client: AsyncClient,
    auth: dict[str, str],
) -> None:
    created = await client.post(
        "/v1/jobs",
        headers={**auth, "Idempotency-Key": "delete"},
        json=CREATE_BODY,
    )
    job_id = created.json()["job_id"]
    assert (await client.delete(f"/v1/jobs/{job_id}", headers=auth)).status_code == 204
    assert (await client.delete(f"/v1/jobs/{job_id}", headers=auth)).status_code == 204
    assert (await client.get("/docs")).status_code == 404
    assert (await client.get("/openapi.json")).status_code == 404


async def test_sse_replays_state_and_closes_with_purged_event(
    client: AsyncClient,
    auth: dict[str, str],
) -> None:
    created = await client.post(
        "/v1/jobs",
        headers={**auth, "Idempotency-Key": "sse-lifecycle"},
        json=CREATE_BODY,
    )
    job_id = created.json()["job_id"]

    stream_task = asyncio.create_task(
        client.get(
            f"/v1/jobs/{job_id}/events",
            headers={**auth, "Last-Event-ID": "999999"},
            timeout=2,
        )
    )
    await asyncio.sleep(0.01)
    deleted = await client.delete(f"/v1/jobs/{job_id}", headers=auth)
    assert deleted.status_code == 204
    streamed = await asyncio.wait_for(stream_task, timeout=2)

    assert streamed.status_code == 200
    assert streamed.headers["content-type"].startswith("text/event-stream")
    assert streamed.headers["cache-control"] == "no-store"
    assert streamed.headers["x-accel-buffering"] == "no"
    assert "event: state" in streamed.text
    assert "event: purged" in streamed.text
    assert "resync" in streamed.text


async def test_all_job_routes_hide_cross_owner_existence(
    client: AsyncClient,
    auth: dict[str, str],
    other_auth: dict[str, str],
) -> None:
    created = await client.post(
        "/v1/jobs",
        headers={**auth, "Idempotency-Key": "all-route-ownership"},
        json=CREATE_BODY,
    )
    job_id = created.json()["job_id"]
    calls = [
        client.get(f"/v1/jobs/{job_id}", headers=other_auth),
        client.post(f"/v1/jobs/{job_id}/submit", headers=other_auth),
        client.get(f"/v1/jobs/{job_id}/events", headers=other_auth),
        client.get(f"/v1/jobs/{job_id}/result", headers=other_auth),
        client.post(
            f"/v1/jobs/{job_id}/ack",
            headers=other_auth,
            content=b"not-json",
        ),
        client.put(
            f"/v1/jobs/{job_id}/assets/not-an-asset",
            headers=other_auth,
            content=b"bad",
        ),
        client.delete(f"/v1/jobs/{job_id}", headers=other_auth),
    ]
    responses = await asyncio.gather(*calls)
    assert {response.status_code for response in responses} == {404}
    assert {response.json()["error"]["code"] for response in responses} == {
        "JOB_NOT_FOUND"
    }


async def test_concurrent_submit_delete_never_returns_internal_error(
    client: AsyncClient,
    auth: dict[str, str],
) -> None:
    for index in range(20):
        created = await client.post(
            "/v1/jobs",
            headers={**auth, "Idempotency-Key": f"submit-delete-{index}"},
            json=CREATE_BODY,
        )
        job_id = created.json()["job_id"]
        submitted, deleted = await asyncio.gather(
            client.post(f"/v1/jobs/{job_id}/submit", headers=auth),
            client.delete(f"/v1/jobs/{job_id}", headers=auth),
        )
        assert submitted.status_code in {200, 202, 410}
        assert submitted.status_code != 500
        assert deleted.status_code == 204


async def test_token_rotation_keeps_owner_access_without_job_migration() -> None:
    old_secret = base64.urlsafe_b64encode(b"o" * 32).decode().rstrip("=")
    new_secret = base64.urlsafe_b64encode(b"n" * 32).decode().rstrip("=")
    old_token = f"h3p.old.{old_secret}"
    new_token = f"h3p.new.{new_secret}"
    old_record = TokenRecord.from_secret(
        kid="old", owner_id="rotating-owner", secret=old_secret
    )
    new_record = TokenRecord.from_secret(
        kid="new", owner_id="rotating-owner", secret=new_secret
    )
    store = CredentialStore([old_record, new_record])
    app = create_app(
        settings=RuntimeSettings(
            environment=Environment.TEST,
            request_rate_capacity=100,
            request_rate_refill_per_second=100.0,
        ),
        credential_store=store,
    )
    old_auth = {"Authorization": f"Bearer {old_token}"}
    new_auth = {"Authorization": f"Bearer {new_token}"}
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://rotation",
        ) as rotation_client:
            created = await rotation_client.post(
                "/v1/jobs",
                headers={**old_auth, "Idempotency-Key": "rotation-job"},
                json=CREATE_BODY,
            )
            job_id = created.json()["job_id"]

            store.replace([new_record])

            assert (
                await rotation_client.get(f"/v1/jobs/{job_id}", headers=old_auth)
            ).status_code == 401
            preserved = await rotation_client.get(
                f"/v1/jobs/{job_id}", headers=new_auth
            )
            assert preserved.status_code == 200
            assert preserved.json()["job_id"] == job_id


async def test_result_reader_limit_returns_stable_rate_limit(
    client: AsyncClient,
    auth: dict[str, str],
) -> None:
    created = await client.post(
        "/v1/jobs",
        headers={**auth, "Idempotency-Key": "reader-limit"},
        json=CREATE_BODY,
    )
    job_id = created.json()["job_id"]
    assert (await client.post(f"/v1/jobs/{job_id}/submit", headers=auth)).status_code in {
        200,
        202,
    }
    await _wait_ready(client, job_id, auth)
    registry = client.app.state.registry  # type: ignore[attr-defined]
    readers = [await registry.open_result("owner-a", job_id) for _ in range(4)]
    try:
        limited = await client.get(f"/v1/jobs/{job_id}/result", headers=auth)
        assert limited.status_code == 429
        assert limited.json()["error"]["code"] == "RATE_LIMITED"
        assert limited.headers["retry-after"] == "1"
    finally:
        for reader in readers:
            reader.close()
