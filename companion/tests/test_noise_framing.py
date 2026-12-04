# SPDX-License-Identifier: Apache-2.0
"""Regression tests for NoiseFrameDecoder's per-assembly and aggregate byte budgets."""
from __future__ import annotations

import pytest

from musegadget.noise import (
    MAX_ASSEMBLY_BYTES,
    MAX_PENDING_ASSEMBLIES,
    MAX_PENDING_BYTES,
    NoiseFrameDecoder,
    NoiseTransportFrame,
    encode_noise_frames,
)
from musegadget.noise import framing
from musegadget.noise.framing import encode_noise_frame


def _chunk(chunk_id: int, index: int, total: int, payload: bytes) -> bytes:
    return encode_noise_frame(
        NoiseTransportFrame(
            chunk_id=chunk_id,
            chunk_index=index,
            total_chunks=total,
            payload=payload,
        )
    )


def test_default_aggregate_budget_is_bounded():
    assert MAX_PENDING_BYTES == MAX_ASSEMBLY_BYTES
    assert MAX_PENDING_BYTES < MAX_PENDING_ASSEMBLIES * MAX_ASSEMBLY_BYTES


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_assembly_bytes": 0},
        {"max_pending_bytes": 0},
        {"max_assembly_bytes": 1024, "max_pending_bytes": 512},
        {"max_pending_assemblies": 0},
        {"assembly_ttl_seconds": 0},
        {"assembly_ttl_seconds": -1},
    ],
)
def test_invalid_decoder_limits_rejected(kwargs):
    with pytest.raises(ValueError):
        NoiseFrameDecoder(**kwargs)


def test_aggregate_pending_budget_rejects_multiple_incomplete_assemblies():
    decoder = NoiseFrameDecoder(max_assembly_bytes=400, max_pending_bytes=1000)

    # Three incomplete assemblies stay individually well below max_assembly_bytes
    # (300 < 400), reaching 900 bytes in aggregate.
    assert decoder.decode(_chunk(1, 0, 2, b"a" * 300)) is None
    assert decoder.decode(_chunk(2, 0, 2, b"b" * 300)) is None
    assert decoder.decode(_chunk(3, 0, 2, b"c" * 300)) is None
    assert decoder.pending_bytes == 900

    # A fourth incomplete assembly pushes aggregate bytes to 1200 > 1000.
    with pytest.raises(ValueError, match="pending noise assemblies exceeded byte budget"):
        decoder.decode(_chunk(4, 0, 2, b"d" * 300))

    assert decoder.pending_bytes == 0
    assert decoder._pending == {}
    with pytest.raises(RuntimeError, match="poisoned"):
        decoder.decode(_chunk(5, 0, 1, b"ok"))


def test_aggregate_pending_budget_exact_boundary_and_plus_one():
    decoder = NoiseFrameDecoder(max_assembly_bytes=500, max_pending_bytes=1000)

    assert decoder.decode(_chunk(1, 0, 3, b"a" * 500)) is None
    assert decoder.decode(_chunk(2, 0, 3, b"b" * 500)) is None
    assert decoder.pending_bytes == 1000

    with pytest.raises(ValueError, match="pending noise assemblies exceeded byte budget"):
        decoder.decode(_chunk(3, 0, 2, b"x"))
    assert decoder.pending_bytes == 0


def test_single_chunk_frame_respects_aggregate_pending_budget():
    decoder = NoiseFrameDecoder(max_assembly_bytes=500, max_pending_bytes=500)

    assert decoder.decode(_chunk(1, 0, 2, b"a" * 450)) is None
    assert decoder.pending_bytes == 450

    with pytest.raises(ValueError, match="pending noise assemblies exceeded byte budget"):
        decoder.decode(_chunk(2, 0, 1, b"b" * 51))
    assert decoder.pending_bytes == 0


def test_completed_assembly_releases_aggregate_budget():
    decoder = NoiseFrameDecoder(max_assembly_bytes=400, max_pending_bytes=600)

    assert decoder.decode(_chunk(1, 0, 2, b"a" * 200)) is None
    assert decoder.decode(_chunk(2, 0, 2, b"b" * 200)) is None
    assert decoder.pending_bytes == 400

    # Completing chunk_id=1 adds 200 (reaching 600 <= 600), then releases all 400 bytes.
    assert decoder.decode(_chunk(1, 1, 2, b"A" * 200)) == b"a" * 200 + b"A" * 200
    assert decoder.pending_bytes == 200

    # Freed budget can now accept another 400-byte assembly alongside chunk_id=2.
    assert decoder.decode(_chunk(3, 0, 2, b"c" * 200)) is None
    assert decoder.decode(_chunk(3, 1, 2, b"C" * 200)) == b"c" * 200 + b"C" * 200
    assert decoder.decode(_chunk(2, 1, 2, b"B" * 200)) == b"b" * 200 + b"B" * 200
    assert decoder.pending_bytes == 0


def test_expired_assembly_releases_aggregate_budget_using_monotonic_clock(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(framing.time, "monotonic", lambda: clock[0])

    decoder = NoiseFrameDecoder(
        max_assembly_bytes=400,
        max_pending_bytes=500,
        assembly_ttl_seconds=10.0,
    )
    assert decoder.decode(_chunk(1, 0, 2, b"a" * 400)) is None
    assert decoder.pending_bytes == 400

    # Advance monotonic clock past TTL; the stale assembly is evicted before budget check.
    clock[0] = 111.0
    assert decoder.decode(_chunk(2, 0, 2, b"b" * 400)) is None
    assert decoder.pending_bytes == 400
    assert list(decoder._pending) == [2]


def test_per_assembly_limit_enforced_within_larger_aggregate_budget():
    decoder = NoiseFrameDecoder(max_assembly_bytes=300, max_pending_bytes=1000)

    assert decoder.decode(_chunk(1, 0, 2, b"a" * 200)) is None
    assert decoder.decode(_chunk(2, 0, 2, b"b" * 200)) is None
    assert decoder.pending_bytes == 400

    with pytest.raises(ValueError, match="assembly exceeded byte budget"):
        decoder.decode(_chunk(2, 1, 2, b"B" * 101))
    assert decoder.pending_bytes == 0
    assert decoder._pending == {}


@pytest.mark.parametrize(
    "bad_frame,match",
    [
        (_chunk(1, 0, 2, b"dup"), "duplicate chunkIndex"),
        (_chunk(1, 1, 3, b"bad"), "inconsistent totalChunks"),
    ],
)
def test_protocol_error_clears_all_pending_bytes(bad_frame, match):
    decoder = NoiseFrameDecoder(max_assembly_bytes=400, max_pending_bytes=1000)
    assert decoder.decode(_chunk(1, 0, 2, b"a" * 200)) is None
    assert decoder.decode(_chunk(2, 0, 2, b"b" * 200)) is None
    assert decoder.pending_bytes == 400

    with pytest.raises(ValueError, match=match):
        decoder.decode(bad_frame)
    assert decoder.pending_bytes == 0
    assert decoder._pending == {}


def test_encode_and_decode_round_trip_releases_pending_bytes():
    payload = b"x" * (128 * 1024)
    decoder = NoiseFrameDecoder(max_assembly_bytes=256 * 1024, max_pending_bytes=256 * 1024)
    frames = encode_noise_frames(payload, chunk_id=42)
    assert len(frames) > 1
    out = None
    for frame in frames:
        out = decoder.decode(frame)
    assert out == payload
    assert decoder.pending_bytes == 0
