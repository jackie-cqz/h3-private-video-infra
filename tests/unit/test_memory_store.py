"""Unit coverage for zero-persistence memory primitives."""

from __future__ import annotations

import hashlib

import pytest

from app.core.memory_store import (
    AssetSlot,
    AssetState,
    EventHub,
    IntegrityMismatch,
    ReaderCancelled,
    ReaderLimitExceeded,
    ResultAccumulator,
    UnsafeEventPayload,
)


def test_asset_upload_commits_without_copying_to_a_file() -> None:
    payload = b"private-image-bytes"
    slot = AssetSlot("asset", max_bytes=1024)
    upload = slot.begin_upload(
        content_length=len(payload),
        expected_sha256=hashlib.sha256(payload).hexdigest(),
    )

    upload.append(payload[:7])
    upload.append(payload[7:])
    upload.finish()
    snapshot = slot.commit(upload)

    assert snapshot.state is AssetState.VERIFIED
    assert snapshot.size == len(payload)
    assert slot.consume() == payload


def test_failed_asset_integrity_check_returns_slot_to_empty() -> None:
    payload = bytearray(b"sensitive")
    slot = AssetSlot("asset", max_bytes=1024)
    upload = slot.begin_upload(
        content_length=len(payload),
        expected_sha256="0" * 64,
    )
    upload.append(payload)

    with pytest.raises(IntegrityMismatch):
        upload.finish()
    slot.abort(upload)

    assert slot.snapshot().state is AssetState.EMPTY
    assert slot.snapshot().size == 0


def test_event_hub_is_byte_bounded_and_rejects_content_fields() -> None:
    hub = EventHub(max_bytes=256, max_event_bytes=192)
    for percent in range(20):
        hub.publish("progress", {"stage": "mock", "percent": percent})

    assert hub.buffered_bytes <= 256
    assert hub.snapshot(0).reset_required is True

    with pytest.raises(UnsafeEventPayload):
        hub.publish("progress", {"prompt": "must-not-enter-sse"})


def test_future_event_cursor_requires_resync_instead_of_losing_events() -> None:
    hub = EventHub(max_bytes=1024, max_event_bytes=512)
    hub.publish("state", {"state": "CREATED"})

    batch = hub.snapshot(999)
    assert batch.reset_required
    assert batch.next_cursor == hub.last_event_id


@pytest.mark.asyncio
async def test_result_reader_is_revoked_before_buffer_wipe() -> None:
    accumulator = ResultAccumulator(max_bytes=1024)
    accumulator.append(b"chunk-one")
    accumulator.append(b"chunk-two")
    blob = accumulator.seal(metadata={"container": "mp4"})
    reader = blob.open_reader()
    stream = reader.iter_chunks()

    first = await anext(stream)
    assert bytes(first) == b"chunk-one"
    first.release()

    blob.close_readers("acknowledged")
    with pytest.raises(ReaderCancelled):
        await anext(stream)

    assert await blob.wait_readers_zero(timeout=0.1)
    assert blob.wipe()
    assert blob.wiped


def test_result_reader_count_is_bounded() -> None:
    accumulator = ResultAccumulator(max_bytes=1024)
    accumulator.append(b"mock-result")
    blob = accumulator.seal(max_readers=2)
    first = blob.open_reader()
    second = blob.open_reader()

    with pytest.raises(ReaderLimitExceeded):
        blob.open_reader()

    first.close()
    replacement = blob.open_reader()
    replacement.close()
    second.close()
