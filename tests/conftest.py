"""Shared process-local ASGI fixtures with no persisted credentials."""

from __future__ import annotations

import base64

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.core.auth import CredentialStore, TokenRecord
from app.core.config import Environment, RuntimeSettings
from app.main import create_app


def _credential(kid: str, owner: str, byte: bytes) -> tuple[str, TokenRecord]:
    secret = base64.urlsafe_b64encode(byte * 32).decode("ascii").rstrip("=")
    return (
        f"h3p.{kid}.{secret}",
        TokenRecord.from_secret(kid=kid, owner_id=owner, secret=secret),
    )


@pytest.fixture
def tokens() -> dict[str, str]:
    primary, _ = _credential("primary", "owner-a", b"a")
    secondary, _ = _credential("secondary", "owner-b", b"b")
    return {"primary": primary, "secondary": secondary}


@pytest_asyncio.fixture
async def client(tokens: dict[str, str]):
    _, first = _credential("primary", "owner-a", b"a")
    _, second = _credential("secondary", "owner-b", b"b")
    settings = RuntimeSettings(
        environment=Environment.TEST,
        request_rate_capacity=10_000,
        request_rate_refill_per_second=10_000.0,
        result_ttl_seconds=60,
    )
    app = create_app(
        settings=settings,
        credential_store=CredentialStore([first, second]),
    )
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as test_client:
            test_client.app = app  # type: ignore[attr-defined]
            yield test_client


@pytest.fixture
def auth(tokens: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['primary']}"}


@pytest.fixture
def other_auth(tokens: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['secondary']}"}

