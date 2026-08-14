#!/usr/bin/env python3
"""Validate the real four-worker Gateway control plane without generating media."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from httpx import ASGITransport, AsyncClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.auth import CredentialStore, issue_credential
from app.core.config import (
    ComfyModelVariant,
    Environment,
    RuntimeSettings,
    WorkerBackend,
)
from app.core.scheduler import WorkerState
from app.main import create_app


class TopologyValidationError(RuntimeError):
    pass


async def _run() -> dict[str, object]:
    issued = issue_credential(kid="m4-topology", owner_id="internal-research")
    app = create_app(
        settings=RuntimeSettings(
            environment=Environment.TEST,
            worker_backend=WorkerBackend.COMFY,
            comfy_model_variant=ComfyModelVariant.FP8_SCALED,
            comfy_port=8188,
            comfy_worker_count=4,
        ),
        credential_store=CredentialStore([issued.record]),
    )
    headers = {"Authorization": f"Bearer {issued.token.get_secret_value()}"}
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://m4-topology",
        ) as client:
            health = await client.get("/v1/health")
            capabilities = await client.get("/v1/capabilities", headers=headers)
        snapshot = await app.state.scheduler.snapshot()
        limits = app.state.scheduler.limits
        expected_ids = tuple(f"comfy-worker-{index}" for index in range(4))
        if (
            health.status_code != 200
            or health.json().get("status") != "ok"
            or health.json().get("workers")
            != {"total": 4, "healthy": 4, "busy": 0}
            or capabilities.status_code != 200
            or tuple(worker.worker_id for worker in snapshot.workers) != expected_ids
            or any(worker.state is not WorkerState.IDLE for worker in snapshot.workers)
            or limits.worker_count != 4
            or limits.max_queue_size != 16
            or limits.max_owner_submitted_jobs != 8
            or limits.max_token_running_jobs != 4
        ):
            raise TopologyValidationError("M4_GATEWAY_TOPOLOGY_INVALID")
    return {
        "status": "PASS",
        "workers": 4,
        "healthy": 4,
        "busy": 0,
        "ports": "8188-8191",
        "admission": "fifo/16/8/4",
        "modes": sorted(capabilities.json().get("modes", [])),
    }


def main() -> int:
    try:
        result = asyncio.run(_run())
    except Exception:
        print('{"status":"FAIL","code":"M4_TOPOLOGY_VALIDATION_FAILED"}')
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
