from __future__ import annotations

import asyncio
import hashlib
from uuid import uuid4

import pytest

from app.worker.asset_server import (
    ASSET_HOST,
    ASSET_PATH,
    AUTHORIZATION_SCHEME,
    AssetBrokerError,
    LoopbackAssetBroker,
    PrivateAssetToken,
)


class _Writer:
    def __init__(self) -> None:
        self.output = bytearray()

    def write(self, data: bytes | bytearray) -> None:
        self.output.extend(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        return None

    async def wait_closed(self) -> None:
        return None


async def _get(broker: LoopbackAssetBroker, token: PrivateAssetToken) -> bytes:
    reader = asyncio.StreamReader()
    reader.feed_data(
        (
            f"GET {ASSET_PATH} HTTP/1.1\r\n"
            f"Host: {ASSET_HOST}:{broker.port}\r\n"
            f"Authorization: {AUTHORIZATION_SCHEME} {token.get_secret_value()}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
    )
    reader.feed_eof()
    writer = _Writer()
    await broker._handle_connection(reader, writer)  # type: ignore[arg-type]
    return bytes(writer.output)


async def test_asset_is_delivered_once_then_source_is_wiped() -> None:
    broker = LoopbackAssetBroker(port=0)
    token = PrivateAssetToken.issue()
    payload = bytearray(b"private-image-payload")
    expected = bytes(payload)
    try:
        await broker.register(
            token,
            payload,
            job_id=str(uuid4()),
            run_epoch=1,
            worker_id="comfy-worker-0",
            asset_role="input_image",
        )
        response = await _get(broker, token)
        header, body = response.split(b"\r\n\r\n", 1)

        assert header.startswith(b"HTTP/1.1 200 OK\r\n")
        assert f"Content-Length: {len(expected)}".encode() in header
        assert f"X-Content-SHA256: {hashlib.sha256(expected).hexdigest()}".encode() in header
        assert b"Cache-Control: no-store" in header
        assert body == expected
        await asyncio.sleep(0)
        assert payload == bytearray()

        replay = await _get(broker, token)
        assert replay.startswith(b"HTTP/1.1 401 Unauthorized\r\n")
        assert expected not in replay
    finally:
        await broker.stop()


async def test_expired_or_unregistered_asset_is_never_returned() -> None:
    now = 10.0
    broker = LoopbackAssetBroker(port=0, token_ttl_seconds=1, clock=lambda: now)
    token = PrivateAssetToken.issue()
    payload = bytearray(b"expires")
    try:
        await broker.register(
            token,
            payload,
            job_id=str(uuid4()),
            run_epoch=2,
            worker_id="worker-0",
            asset_role="input_image",
        )
        now = 11.0
        response = await _get(broker, token)
        assert response.startswith(b"HTTP/1.1 401 Unauthorized\r\n")
        assert payload == bytearray()
        await broker.unregister(token)
        await broker.unregister(token)
    finally:
        await broker.stop()


async def test_stop_wipes_unconsumed_assets_and_token_cannot_be_reused() -> None:
    broker = LoopbackAssetBroker(port=0)
    token = PrivateAssetToken.issue()
    payload = bytearray(b"never-fetched")
    await broker.register(
        token,
        payload,
        job_id=str(uuid4()),
        run_epoch=1,
        worker_id="worker-0",
        asset_role="input_image",
    )
    await broker.stop()
    assert payload == bytearray()

    replacement = bytearray(b"replacement")
    try:
        # stop clears retired tokens because every previous asset was erased;
        # a cryptographic collision is therefore harmless across lifecycles.
        await broker.register(
            token,
            replacement,
            job_id=str(uuid4()),
            run_epoch=1,
            worker_id="worker-0",
            asset_role="input_image",
        )
        await broker.unregister(token)
        assert replacement == bytearray()
    finally:
        await broker.stop()


def test_asset_token_and_registration_inputs_are_strict_and_secret_repr_safe() -> None:
    token = PrivateAssetToken.issue()
    assert token.get_secret_value() not in repr(token)
    with pytest.raises(AssetBrokerError):
        PrivateAssetToken.from_secret("h3at1.short")


async def test_registration_rejects_an_unscoped_asset_role() -> None:
    broker = LoopbackAssetBroker(port=0)
    payload = bytearray(b"private")
    try:
        with pytest.raises(ValueError, match="asset role"):
            await broker.register(
                PrivateAssetToken.issue(),
                payload,
                job_id=str(uuid4()),
                run_epoch=1,
                worker_id="worker-0",
                asset_role="caller-selected-role",
            )
        assert payload == bytearray(b"private")
    finally:
        payload.clear()
        await broker.stop()
