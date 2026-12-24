"""Bridge: Jade reaches this server and Jellyfin from outside the house through iroh, with nothing to
open on the router and no VPN.

Jade-Server is an iroh endpoint with a fixed identity (kept in the data folder). The app learns its
ticket and a secret token once, at home, from GET /api/v1/bridge. Away from home it connects through
iroh (directly when the networks allow it, else through a relay) and opens one stream per TCP
connection: the first frame names the target ("jellyfin" or "server") and carries the token, then
the bytes go back and forth untouched. Jellyfin still asks for its own login on top of this.

Pairing without the address: the page /pair shows a QR (a jade://pair link with the ticket and a
one-time code). The app dials the ticket and opens a stream with target "pair" and the code as token;
the server answers with the bridge token, once, and the code stops working.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import struct
import time
from pathlib import Path
from urllib.parse import urlsplit

from jade_server.config import Settings

ALPN = b"jade/bridge/1"
MAX_HEADER = 16 * 1024
CHUNK = 64 * 1024
PAIR_SECONDS = 10 * 60

log = logging.getLogger(__name__)


def encode_frame(payload: dict) -> bytes:
    body = json.dumps(payload).encode()
    return struct.pack(">I", len(body)) + body


async def read_frame(recv) -> tuple[dict, bytes]:
    """The first frame of a stream and any bytes that came after it."""
    buffer = b""
    while True:
        if len(buffer) >= 4:
            (length,) = struct.unpack(">I", buffer[:4])
            if length > MAX_HEADER:
                raise ValueError("header too large")
            if len(buffer) >= 4 + length:
                return json.loads(buffer[4 : 4 + length]), buffer[4 + length :]
        data = await recv.read(CHUNK)
        if not data:
            raise ConnectionError("stream closed before the header")
        buffer += bytes(data)


def target_address(url: str, default_port: int) -> tuple[str, int]:
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else default_port)
    return parts.hostname or "127.0.0.1", port


class Bridge:
    def __init__(self, settings: Settings, *, offline: bool = False) -> None:
        self.settings = settings
        # Tests: no relays and no address lookup, only direct connections on this machine.
        self.offline = offline
        self.endpoint = None
        self.ticket: str | None = None
        self.status = "off"
        self.error: str | None = None
        self._tasks: set[asyncio.Task] = set()
        self._accept_task: asyncio.Task | None = None
        # One-time pairing codes and when they stop working (monotonic seconds).
        self._pair_codes: dict[str, float] = {}
        self.secret_key, self.token = self._identity()
        self.targets = {
            "jellyfin": target_address(settings.jellyfin_url, 8096),
            "server": ("127.0.0.1", settings.port),
        }

    @property
    def identity_path(self) -> Path:
        return self.settings.data_dir / "bridge.json"

    def _identity(self) -> tuple[bytes, str]:
        """The same identity across restarts, so the app paired once keeps working."""
        path = self.identity_path
        if path.exists():
            data = json.loads(path.read_text())
            return bytes.fromhex(data["secretKey"]), data["token"]
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        key, token = secrets.token_bytes(32), secrets.token_urlsafe(32)
        path.write_text(json.dumps({"secretKey": key.hex(), "token": token}))
        path.chmod(0o600)
        return key, token

    async def start(self) -> None:
        self.status = "starting"
        try:
            import iroh

            relay = self.settings.bridge_relay.strip()
            options = iroh.EndpointOptions(
                preset=iroh.preset_n0_disable_relay() if self.offline else iroh.preset_n0(),
                secret_key=self.secret_key,
                alpns=[ALPN],
                relay_mode=iroh.RelayMode.custom_from_urls([relay]) if relay and not self.offline else None,
            )
            self.endpoint = await iroh.Endpoint.bind(options)
            if not self.offline:
                try:
                    await asyncio.wait_for(self.endpoint.online(), timeout=20)
                except TimeoutError:
                    log.warning("Bridge: no relay reached yet; only direct connections will work for now")
            self.ticket = str(iroh.EndpointTicket.from_addr(self.endpoint.addr()))
            self._accept_task = asyncio.create_task(self._accept_loop())
            self.status = "online"
            log.info("Bridge online, id %s", self.endpoint.id())
        except Exception as error:  # noqa: BLE001 - the rest of the server works without the bridge
            self.status = "failed"
            self.error = str(error)
            log.exception("Bridge could not start")

    async def stop(self) -> None:
        if self._accept_task:
            self._accept_task.cancel()
        for task in list(self._tasks):
            task.cancel()
        if self.endpoint is not None:
            try:
                await self.endpoint.close()
            except Exception:  # noqa: BLE001 - shutting down
                pass
        self.status = "off"

    def info(self) -> dict:
        """What the app keeps to reach this server from outside."""
        return {
            "status": self.status,
            "ticket": self.ticket,
            "token": self.token,
            "alpn": ALPN.decode(),
            "endpointId": str(self.endpoint.id()) if self.endpoint is not None else None,
        }

    def prove(self, nonce: str) -> str:
        """Shows that this is the server a phone was paired with, without revealing the token they share.
        The app asks before sending its access to an address on a local network."""
        return hmac.new(self.token.encode(), f"jade-identity:{nonce}".encode(), hashlib.sha256).hexdigest()

    def new_pair_code(self) -> str:
        """A code for one phone, valid for ten minutes."""
        now = time.monotonic()
        self._pair_codes = {code: until for code, until in self._pair_codes.items() if until > now}
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        code = "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3))
        self._pair_codes[code] = now + PAIR_SECONDS
        return code

    def _use_pair_code(self, code: str) -> bool:
        until = self._pair_codes.pop(code, None)
        return until is not None and until > time.monotonic()

    def pair_link(self, code: str, name: str = "Jade-Server") -> str | None:
        """What the QR holds: jade://pair?t=<ticket>&c=<code>&n=<name>."""
        if not self.ticket:
            return None
        from urllib.parse import urlencode

        return "jade://pair?" + urlencode({"t": self.ticket, "c": code, "n": name})

    def _spawn(self, coroutine) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _accept_loop(self) -> None:
        while True:
            try:
                incoming = await self.endpoint.accept_next()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one bad handshake must not stop the bridge
                log.exception("Bridge: accept failed, going on")
                await asyncio.sleep(0.5)
                continue
            if incoming is None:
                return
            self._spawn(self._serve(incoming))

    async def _serve(self, incoming) -> None:
        try:
            connection = await (await incoming.accept()).connect()
        except Exception:  # noqa: BLE001 - a client that went away
            return
        while True:
            try:
                stream = await connection.accept_bi()
            except Exception:  # noqa: BLE001 - connection closed
                return
            self._spawn(self.handle_stream(stream.recv(), stream.send()))

    async def handle_stream(self, recv, send) -> None:
        try:
            header, rest = await read_frame(recv)
        except Exception:  # noqa: BLE001 - garbage or a dropped stream
            return
        token = str(header.get("token", ""))
        if header.get("target") == "pair":
            if self._use_pair_code(token.strip().upper()):
                await send.write_all(encode_frame({"ok": True, "token": self.token}))
                log.info("Bridge: a phone was paired")
            else:
                await send.write_all(encode_frame({"ok": False, "message": "code expired or already used"}))
            try:
                await send.finish()
            except Exception:  # noqa: BLE001
                pass
            return
        target = self.targets.get(str(header.get("target", "")))
        if not secrets.compare_digest(token, self.token) or target is None:
            await self._refuse(send, "not allowed")
            return
        try:
            reader, writer = await asyncio.open_connection(*target)
        except OSError as error:
            await self._refuse(send, f"{header.get('target')} unreachable: {error}")
            return
        await send.write_all(encode_frame({"ok": True}))
        if rest:
            writer.write(rest)
        await asyncio.gather(self._upstream(recv, writer), self._downstream(reader, send), return_exceptions=True)
        writer.close()

    @staticmethod
    async def _refuse(send, message: str) -> None:
        try:
            await send.write_all(encode_frame({"ok": False, "message": message}))
            await send.finish()
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    async def _upstream(recv, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                data = await recv.read(CHUNK)
                if not data:
                    break
                writer.write(bytes(data))
                await writer.drain()
        finally:
            if writer.can_write_eof():
                writer.write_eof()

    @staticmethod
    async def _downstream(reader: asyncio.StreamReader, send) -> None:
        try:
            while True:
                data = await reader.read(CHUNK)
                if not data:
                    break
                await send.write_all(data)
        finally:
            try:
                await send.finish()
            except Exception:  # noqa: BLE001
                pass
