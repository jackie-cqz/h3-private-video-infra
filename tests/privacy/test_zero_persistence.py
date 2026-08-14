"""M1 disk/log canary checks for request, asset and result content."""

from __future__ import annotations

import hashlib
from pathlib import Path

from httpx import AsyncClient


def _files(root: Path) -> set[Path]:
    return {path.relative_to(root) for path in root.rglob("*") if path.is_file()}


async def test_private_canaries_do_not_create_files_or_enter_audit_ring(
    client: AsyncClient,
    auth: dict[str, str],
    tmp_path: Path,
) -> None:
    prompt_canary = "PROMPT_CANARY_7f0ad209"
    asset_canary = b"ASSET_CANARY_58fc1b21"
    before = _files(tmp_path)
    body = {
        "mode": "i2v",
        "prompt": prompt_canary,
        "width": 768,
        "height": 768,
        "duration_seconds": 5,
        "steps": 20,
        "seed": 1,
        "audio": False,
    }
    created = await client.post(
        "/v1/jobs",
        headers={**auth, "Idempotency-Key": "privacy-canary"},
        json=body,
    )
    asset_id = created.json()["assets"][0]["asset_id"]
    job_id = created.json()["job_id"]
    uploaded = await client.put(
        f"/v1/jobs/{job_id}/assets/{asset_id}",
        headers={
            **auth,
            "Content-Type": "application/octet-stream",
            "X-Content-SHA256": hashlib.sha256(asset_canary).hexdigest(),
        },
        content=asset_canary,
    )
    assert uploaded.status_code == 200
    assert await client.delete(f"/v1/jobs/{job_id}", headers=auth)

    assert _files(tmp_path) == before
    audit = client.app.state.audit.handler.snapshot()  # type: ignore[attr-defined]
    encoded_audit = repr(audit).encode()
    assert prompt_canary.encode() not in encoded_audit
    assert asset_canary not in encoded_audit
    assert job_id.encode() not in encoded_audit


async def test_validation_error_does_not_echo_rejected_prompt(
    client: AsyncClient,
    auth: dict[str, str],
) -> None:
    canary = "REJECTED_PROMPT_CANARY_92e5"
    response = await client.post(
        "/v1/jobs",
        headers={**auth, "Idempotency-Key": "invalid-prompt"},
        json={
            "mode": "t2v",
            "prompt": canary + "\x00",
            "width": 768,
            "height": 768,
            "duration_seconds": 5,
            "steps": 20,
            "seed": 1,
            "audio": False,
        },
    )
    assert response.status_code == 422
    assert canary not in response.text
    assert response.headers["cache-control"] == "no-store"

