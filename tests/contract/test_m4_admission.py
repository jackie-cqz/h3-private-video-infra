from __future__ import annotations

import asyncio
import base64

from httpx import ASGITransport, AsyncClient

from app.core.auth import CredentialStore, TokenRecord
from app.core.config import Environment, RuntimeSettings
from app.main import create_app
from app.mock.worker import MockWorkerConfig


CREATE_BODY = {
    "mode": "t2v",
    "prompt": "m4 admission contract canary",
    "width": 768,
    "height": 768,
    "duration_seconds": 5,
    "steps": 1,
    "seed": 41,
    "audio": False,
}


def _credential(index: int, *, owner_id: str | None = None) -> tuple[str, TokenRecord]:
    kid = f"m4-{index}"
    secret = base64.urlsafe_b64encode(bytes([index + 1]) * 32).decode().rstrip("=")
    token = f"h3p.{kid}.{secret}"
    return token, TokenRecord.from_secret(
        kid=kid,
        owner_id=owner_id or f"owner-{index}",
        secret=secret,
    )


async def _create(
    client: AsyncClient,
    token: str,
    index: int,
) -> str:
    response = await client.post(
        "/v1/jobs",
        headers={
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": f"m4-admission-{index}",
        },
        json={**CREATE_BODY, "seed": index},
    )
    assert response.status_code == 201
    return str(response.json()["job_id"])


def _app(records: list[TokenRecord]):
    return create_app(
        settings=RuntimeSettings(
            environment=Environment.TEST,
            request_rate_capacity=10_000,
            request_rate_refill_per_second=10_000.0,
        ),
        credential_store=CredentialStore(records),
        mock_worker_config=MockWorkerConfig(
            inference_delay_seconds=30,
            encoding_delay_seconds=0,
            chunk_delay_seconds=0,
            chunk_size_bytes=64,
        ),
    )


async def test_http_profile_allows_four_running_plus_sixteen_waiting_only() -> None:
    issued = [_credential(index) for index in range(21)]
    app = _app([record for _, record in issued])
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://m4-admission",
        ) as client:
            jobs = [
                await _create(client, token, index)
                for index, (token, _) in enumerate(issued)
            ]
            for index in range(4):
                response = await client.post(
                    f"/v1/jobs/{jobs[index]}/submit",
                    headers={"Authorization": f"Bearer {issued[index][0]}"},
                )
                assert response.status_code == 202
            for _ in range(100):
                if (await app.state.scheduler.snapshot()).running_count == 4:
                    break
                await asyncio.sleep(0.01)
            assert (await app.state.scheduler.snapshot()).running_count == 4

            for index in range(4, 20):
                response = await client.post(
                    f"/v1/jobs/{jobs[index]}/submit",
                    headers={"Authorization": f"Bearer {issued[index][0]}"},
                )
                assert response.status_code == 202
                assert response.json()["queue_position"] == index - 3

            rejected = await client.post(
                f"/v1/jobs/{jobs[20]}/submit",
                headers={"Authorization": f"Bearer {issued[20][0]}"},
            )
            assert rejected.status_code == 429
            assert rejected.json()["error"]["code"] == "QUEUE_FULL"
            assert rejected.headers["retry-after"] == "1"
            snapshot = await app.state.scheduler.snapshot()
            assert snapshot.running_count == 4
            assert snapshot.queue_depth == 16
            assert snapshot.largest_token_running_count == 1


async def test_http_owner_cap_is_eight_across_running_and_waiting_jobs() -> None:
    token, record = _credential(0, owner_id="single-owner")
    app = _app([record])
    auth = {"Authorization": f"Bearer {token}"}
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://m4-owner-cap",
        ) as client:
            jobs = [await _create(client, token, index) for index in range(9)]
            for job_id in jobs[:8]:
                assert (
                    await client.post(f"/v1/jobs/{job_id}/submit", headers=auth)
                ).status_code == 202
            rejected = await client.post(
                f"/v1/jobs/{jobs[8]}/submit", headers=auth
            )
            assert rejected.status_code == 429
            assert rejected.json()["error"]["code"] == "RATE_LIMITED"
            assert rejected.headers["retry-after"] == "1"
            assert (
                await app.state.scheduler.snapshot()
            ).largest_owner_submission_count == 8
