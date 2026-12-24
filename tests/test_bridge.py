"""The iroh bridge, end to end on this machine: a client endpoint reaches a local TCP service through it."""

from __future__ import annotations

import asyncio

import iroh
import pytest

from jade_server.bridge import ALPN, Bridge, encode_frame, read_frame
from jade_server.config import Settings


async def echo_server() -> tuple[asyncio.Server, int]:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while data := await reader.read(65536):
            writer.write(b"echo:" + data)
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


@pytest.fixture
async def bridge(tmp_path):
    server, port = await echo_server()
    settings = Settings(
        music_dir=tmp_path / "music", data_dir=tmp_path / "data", jellyfin_url=f"http://127.0.0.1:{port}"
    )
    bridge = Bridge(settings, offline=True)
    await bridge.start()
    assert bridge.status == "online", bridge.error
    yield bridge
    await bridge.stop()
    server.close()


async def connect(bridge: Bridge):
    client = await iroh.Endpoint.bind(iroh.EndpointOptions(preset=iroh.preset_n0_disable_relay()))
    ticket = iroh.EndpointTicket.from_string(bridge.ticket)
    connection = await client.connect(ticket.endpoint_addr(), ALPN)
    return client, connection


async def test_reaches_jellyfin_through_the_bridge(bridge):
    client, connection = await connect(bridge)
    stream = await connection.open_bi()
    send, recv = stream.send(), stream.recv()
    await send.write_all(encode_frame({"token": bridge.token, "target": "jellyfin"}) + b"hello")
    reply, rest = await asyncio.wait_for(read_frame(recv), 10)
    assert reply == {"ok": True}
    received = rest
    while len(received) < len(b"echo:hello"):
        received += bytes(await asyncio.wait_for(recv.read(1024), 10))
    assert received == b"echo:hello"
    await send.finish()
    await client.close()


async def test_wrong_token_is_refused(bridge):
    client, connection = await connect(bridge)
    stream = await connection.open_bi()
    await stream.send().write_all(encode_frame({"token": "nope", "target": "jellyfin"}))
    reply, _ = await asyncio.wait_for(read_frame(stream.recv()), 10)
    assert reply["ok"] is False
    await client.close()


async def test_identity_survives_a_restart(tmp_path):
    settings = Settings(music_dir=tmp_path / "music", data_dir=tmp_path / "data")
    first, second = Bridge(settings), Bridge(settings)
    assert first.secret_key == second.secret_key
    assert first.token == second.token
    assert (tmp_path / "data" / "bridge.json").stat().st_mode & 0o777 == 0o600


async def test_pair_code_gives_the_token_once(bridge):
    code = bridge.new_pair_code()
    link = bridge.pair_link(code)
    assert link.startswith("jade://pair?t=") and "c=" in link
    client, connection = await connect(bridge)
    for expected in (True, False):
        stream = await connection.open_bi()
        await stream.send().write_all(encode_frame({"token": code.lower(), "target": "pair"}))
        reply, _ = await asyncio.wait_for(read_frame(stream.recv()), 10)
        assert reply["ok"] is expected
        if expected:
            assert reply["token"] == bridge.token
    await client.close()


async def test_pair_page_shows_a_qr(tmp_path):
    from httpx import ASGITransport, AsyncClient

    from jade_server.app import create_app

    settings = Settings(music_dir=tmp_path / "music", data_dir=tmp_path / "data", jellyfin_url="http://127.0.0.1:1")
    app = create_app(settings, start_worker=False)
    bridge = Bridge(settings, offline=True)
    await bridge.start()
    app.state.bridge = bridge
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        page = await client.get("/pair")
        italian = await client.get("/pair", headers={"Accept-Language": "it-IT,it;q=0.9,en;q=0.8"})
        french = await client.get("/pair", headers={"Accept-Language": "fr-FR,it;q=0.5"})
    await bridge.stop()
    assert page.status_code == 200
    assert "<svg" in page.text and "jade://pair?t=" in page.text
    assert "viewBox" in page.text  # without it the QR stays tiny in its corner
    assert '<html lang="en"' in page.text and "Pair a phone" in page.text
    assert '<html lang="it"' in italian.text and "Abbina un telefono" in italian.text
    assert '<html lang="en"' in french.text


async def test_proves_its_identity_without_revealing_the_token(ctx, bridge):
    nonce = "ab" * 32
    path = f"/api/v1/identity?nonce={nonce}"
    assert (await ctx.client.get(path)).status_code == 404  # the bridge is off here
    ctx.app.state.bridge = bridge
    bridge.token = "t0k"
    response = await ctx.client.get(path)
    # The same value is checked in the app (JadeServerClientTests).
    assert response.json() == {
        "name": "Jade-Server",
        "proof": "285b7385d072c258cacd0e416e7c49dc79e2e8afe7b37e6a23b44f13f3d941ff",
    }
    assert (await ctx.client.get("/api/v1/identity?nonce=short")).status_code == 422
