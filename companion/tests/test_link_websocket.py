# SPDX-License-Identifier: Apache-2.0
"""Exercise WebSocket resource limits before Noise or application validation."""
from __future__ import annotations

import asyncio
import struct
import zlib
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.extensions.permessage_deflate import PerMessageDeflate
from websockets.frames import CloseCode, Frame, Opcode
from websockets.http11 import Response

from musegadget.link_client import (
    MAX_INBOUND_MESSAGE,
    MAX_NOISE_ASSEMBLY_BYTES,
    MAX_NOISE_PENDING_BYTES,
    DeviceDescription,
    LinkSession,
    Outcome,
)
from musegadget.noise import (
    ApplicationResponse,
    NoiseTransportFrame,
    NoiseXXInitiator,
    NoiseXXResponder,
    ServiceFrame,
    encode_noise_frames,
)
from musegadget.noise.framing import encode_noise_frame
from musegadget.noise.transport import encode_response_envelope

WS_LIMIT = 64 * 1024


@pytest.fixture(autouse=True)
def no_loopback_proxy(monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1")


def _session():
    return LinkSession(
        noise_host="hatch.metaaivm.com", vm_id="test-vm", vm_auth_token="test-token",
        device=DeviceDescription("test-device", "test", "0.1.0", {}),
        run_command=lambda *args: {"ok": False},
    )


@asynccontextmanager
async def _connection(handler):
    # Use _open's production options, not the injected in-memory test connector.
    async with serve(handler, "127.0.0.1", 0, compression="deflate", close_timeout=1) as server:
        session = _session()
        port = server.sockets[0].getsockname()[1]
        session._url = f"ws://127.0.0.1:{port}/v1/noise?vm_id=test-vm"
        session._validate_destination = lambda uri: None
        ws = await session._open()
        try:
            yield session, ws
        finally:
            await ws.close()


async def _assert_rejected(session, ws, phase, code, monkeypatch):
    process_noise = Mock(side_effect=AssertionError("hostile message reached Noise"))
    monkeypatch.setattr(NoiseXXInitiator, "read_message2", process_noise)
    if phase == "handshake":
        with pytest.raises(ConnectionClosedError):
            await asyncio.wait_for(session._handshake(ws), 2)
    else:
        session._ws = ws
        session._transport = SimpleNamespace(decrypt_frame=process_noise)
        assert await asyncio.wait_for(session._read_loop(), 2) is Outcome.CLOSED
    assert ws.protocol.close_sent is not None
    assert ws.protocol.close_sent.code == code
    process_noise.assert_not_called()


def test_open_sets_websocket_resource_limits(monkeypatch):
    connect = AsyncMock(return_value=object())
    monkeypatch.setattr("websockets.asyncio.client.connect", connect)
    asyncio.run(_session()._open())
    options = connect.call_args.kwargs
    assert options["max_size"] == WS_LIMIT
    assert options["max_queue"] == 4
    assert options["compression"] is None


@pytest.mark.parametrize("phase", ["handshake", "transport"])
@pytest.mark.parametrize("opcode", [Opcode.BINARY, Opcode.TEXT], ids=["binary", "text"])
@pytest.mark.parametrize("attack", ["frame", "fragmented", "length-header"])
def test_oversized_messages_are_rejected_before_noise(phase, opcode, attack, monkeypatch):
    async def scenario():
        async def endpoint(ws):
            if phase == "handshake":
                await ws.recv()  # Noise message 1
            if attack == "length-header":
                # A huge advertised length must fail without waiting for its body.
                wire = struct.pack("!BBQ", 0x80 | opcode, 127, 1 << 40)
            elif attack == "fragmented":
                # Every fragment fits, but their sum doesn't. Never send FIN:
                # rejection must happen during assembly, not after recv().
                chunk = b"x" * (WS_LIMIT // 2)
                wire = b"".join(frame.serialize(mask=False) for frame in (
                    Frame(opcode, chunk, fin=False),
                    Frame(Opcode.CONT, chunk, fin=False),
                    Frame(Opcode.CONT, b"x", fin=False),
                ))
            else:
                wire = Frame(opcode, b"x" * (WS_LIMIT + 1)).serialize(mask=False)
            # Deliberately bypass the server's send API to model a hostile peer.
            ws.transport.write(wire)
            await ws.wait_closed()

        async with _connection(endpoint) as (session, ws):
            await _assert_rejected(session, ws, phase, CloseCode.MESSAGE_TOO_BIG, monkeypatch)

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["handshake", "transport"])
def test_compression_is_not_negotiated_or_inflated(phase, monkeypatch):
    decoder = Mock(side_effect=AssertionError("compressed input was inflated"))
    monkeypatch.setattr(PerMessageDeflate, "decode", decoder)
    offers = []

    async def scenario():
        async def endpoint(ws):
            offers.extend(ws.request.headers.get_all("Sec-WebSocket-Extensions"))
            if phase == "handshake":
                await ws.recv()
            compressor = zlib.compressobj(wbits=-15)
            compressed = compressor.compress(b"x" * (WS_LIMIT * 16))
            compressed += compressor.flush(zlib.Z_SYNC_FLUSH)
            wire = bytearray(Frame(Opcode.BINARY, compressed[:-4]).serialize(mask=False))
            wire[0] |= 0x40  # RSV1: permessage-deflate, despite no negotiation
            assert len(wire) < WS_LIMIT
            ws.transport.write(wire)
            await ws.wait_closed()

        async with _connection(endpoint) as (session, ws):
            await _assert_rejected(session, ws, phase, CloseCode.PROTOCOL_ERROR, monkeypatch)
            assert ws.protocol.extensions == []

    asyncio.run(scenario())
    assert offers == []
    decoder.assert_not_called()


@pytest.mark.parametrize("fragmented", [False, True])
def test_valid_noise_handshake_and_large_chunked_response_still_work(fragmented):
    body = b"x" * (WS_LIMIT * 2)

    async def scenario():
        async def endpoint(ws):
            responder = NoiseXXResponder()
            responder.initialize()
            await ws.send(responder.read_message1_and_write_message2(await ws.recv()))
            responder.read_message3(await ws.recv())
            send, _ = responder.split()
            response = ServiceFrame.response(1, ApplicationResponse(
                status=200, body=body, end_body=True,
            ))
            for plain in encode_noise_frames(encode_response_envelope(response), chunk_id=-1):
                encrypted = send.encrypt_with_ad(b"", plain)
                if fragmented:
                    await ws.send([encrypted[:32], encrypted[32:]])
                else:
                    await ws.send(encrypted)
            await ws.wait_closed()

        async with _connection(endpoint) as (session, ws):
            transport = await asyncio.wait_for(session._handshake(ws), 2)
            response = None
            chunks = 0
            while response is None:
                raw = await asyncio.wait_for(ws.recv(), 2)
                assert len(raw) <= WS_LIMIT
                response = transport.decrypt_frame(raw)
                chunks += 1
            assert chunks > 1
            assert response.kind == "response"
            assert response.value.status == 200
            assert response.value.body == body

    asyncio.run(scenario())


def test_handshake_configures_bounded_noise_assembly_budgets():
    async def scenario():
        async def endpoint(ws):
            responder = NoiseXXResponder()
            responder.initialize()
            await ws.send(responder.read_message1_and_write_message2(await ws.recv()))
            responder.read_message3(await ws.recv())
            await ws.wait_closed()

        async with _connection(endpoint) as (session, ws):
            transport = await asyncio.wait_for(session._handshake(ws), 2)
            assert transport._decoder._max_assembly_bytes == MAX_NOISE_ASSEMBLY_BYTES
            assert transport._decoder._max_pending_bytes == MAX_NOISE_PENDING_BYTES
            assert MAX_NOISE_ASSEMBLY_BYTES >= MAX_INBOUND_MESSAGE
            assert MAX_NOISE_PENDING_BYTES <= 8 * 1024 * 1024

    asyncio.run(scenario())


def test_incomplete_noise_assemblies_are_capped_in_aggregate_over_websocket(monkeypatch):
    from musegadget import link_client

    # Keep the test fast while exercising the real WebSocket + Noise path:
    # each assembly stays under the per-assembly cap, but three incomplete
    # assemblies exceed the aggregate cap before any response completes.
    monkeypatch.setattr(link_client, "MAX_NOISE_ASSEMBLY_BYTES", 80 * 1024)
    monkeypatch.setattr(link_client, "MAX_NOISE_PENDING_BYTES", 150 * 1024)

    async def scenario():
        async def endpoint(ws):
            responder = NoiseXXResponder()
            responder.initialize()
            await ws.send(responder.read_message1_and_write_message2(await ws.recv()))
            responder.read_message3(await ws.recv())
            send, _ = responder.split()
            for chunk_id in range(1, 5):
                plain = encode_noise_frame(
                    NoiseTransportFrame(
                        chunk_id=chunk_id,
                        chunk_index=0,
                        total_chunks=2,
                        payload=b"x" * (60 * 1024),
                    )
                )
                try:
                    await ws.send(send.encrypt_with_ad(b"", plain))
                except ConnectionClosedError:
                    break
            await ws.wait_closed()

        async with _connection(endpoint) as (session, ws):
            session._ws = ws
            session._transport = await asyncio.wait_for(session._handshake(ws), 2)
            with pytest.raises(ValueError, match="pending noise assemblies exceeded byte budget"):
                await asyncio.wait_for(session._read_loop(), 2)
            assert session._transport._decoder.pending_bytes == 0
            assert session._transport._dead is True

    asyncio.run(scenario())


@pytest.mark.parametrize("status_code", [301, 302, 307, 308])
def test_websocket_redirects_are_refused_without_connecting_to_target(status_code):
    target_hits = []

    async def scenario():
        async def target_handler(ws):
            target_hits.append(ws.request.path)
            await ws.wait_closed()

        async with serve(target_handler, "127.0.0.1", 0, close_timeout=1) as target_server:
            target_port = target_server.sockets[0].getsockname()[1]
            target_url = f"ws://127.0.0.1:{target_port}/v1/noise?vm_id=hijacked"

            async def redirect_request(conn, req):
                return Response(
                    status_code,
                    "Redirect",
                    Headers([("Location", target_url)]),
                )

            async def unused_handler(ws):
                await ws.wait_closed()

            async with serve(
                unused_handler, "127.0.0.1", 0, process_request=redirect_request, close_timeout=1,
            ) as origin_server:
                origin_port = origin_server.sockets[0].getsockname()[1]
                session = _session()
                session._url = f"ws://127.0.0.1:{origin_port}/v1/noise?vm_id=test-vm"
                session._validate_destination = lambda uri: None
                with pytest.raises(InvalidStatus) as exc_info:
                    await asyncio.wait_for(session._open(), 2)
                assert exc_info.value.response.status_code == status_code

    asyncio.run(scenario())
    assert target_hits == []


@pytest.mark.parametrize(
    "bad_url",
    [
        "wss://evil.example/v1/noise?vm_id=test-vm",
        "wss://hatch.metaaivm.com:8443/v1/noise?vm_id=test-vm",
        "wss://user:pass@hatch.metaaivm.com/v1/noise?vm_id=test-vm",
        "ws://hatch.metaaivm.com/v1/noise?vm_id=test-vm",
        "ws://127.0.0.1:8080/v1/noise?vm_id=test-vm",
    ],
)
def test_untrusted_noise_websocket_urls_are_rejected_before_connecting(bad_url, monkeypatch):
    connect = AsyncMock(side_effect=AssertionError("should not connect to untrusted URL"))
    monkeypatch.setattr("websockets.asyncio.client.connect", connect)
    session = _session()
    session._url = bad_url
    with pytest.raises(ConnectionError):
        asyncio.run(session._open())
    connect.assert_not_called()
