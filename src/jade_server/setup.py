"""First configuration, from the browser: finds Jellyfin, makes its API key, checks the music folder and
writes the Soulseek account for slskd. The page is in `web/`, its addresses in `routes/setup.py`.

A new server starts with only this page (`create_setup_app`). When it is done the answers go in
data/config.json and the real server starts in its place, in the same process.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import secrets
import struct
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

import httpx

from jade_server.checkup import PathMapper
from jade_server.clients.jellyfin import JellyfinClient, JellyfinError, JellyfinUnreachable
from jade_server.clients.slskd import SlskdClient, SlskdError
from jade_server.config import Settings, write_private

log = logging.getLogger("jade_server.setup")

# Jellyfin's own port first, then the ones people move it to when 8096 is taken.
JELLYFIN_PORTS = (8096, 8097, 8098, 8095, 8899, 8086, 18096, 28096, 30013, 80)
SESSION_SECONDS = 60 * 60


@dataclass
class SetupState:
    """The answers given so far. They stay in memory until the last step."""

    settings: Settings
    restart: Callable[[], None]
    # True on a server never configured: whoever is at home can answer. False on a running one: an
    # administrator of its Jellyfin has to sign in first, and gets a session.
    first_time: bool = True
    values: dict = field(default_factory=dict)
    jellyfin_name: str | None = None
    sessions: dict[str, float] = field(default_factory=dict)

    @property
    def draft_path(self) -> Path:
        return self.settings.data_dir / "setup-draft.json"

    def remember(self) -> None:
        """Fixing the music folder means starting the container again: Jellyfin must not be asked twice."""
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        write_private(self.draft_path, json.dumps({"values": self.values, "name": self.jellyfin_name}))

    def recall(self) -> None:
        try:
            draft = json.loads(self.draft_path.read_text())
            self.values, self.jellyfin_name = dict(draft["values"]), draft["name"]
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def new_session(self) -> str:
        now = time.monotonic()
        self.sessions = {token: until for token, until in self.sessions.items() if until > now}
        token = secrets.token_urlsafe(32)
        self.sessions[token] = now + SESSION_SECONDS
        return token

    def allows(self, token: str | None) -> bool:
        return self.first_time or self.sessions.get(token or "", 0) > time.monotonic()

    def value(self, name: str):
        return self.values.get(name, getattr(self.settings, name))

    def jellyfin(self) -> JellyfinClient:
        return JellyfinClient(self.value("jellyfin_url"), self.value("jellyfin_api_key"))


# ----- Jellyfin -----


def clean_url(text: str) -> str:
    """ "192.168.1.10:8096/web/" → "http://192.168.1.10:8096". Raises ValueError when it is not an address."""
    text = text.strip()
    if "://" not in text:
        text = "http://" + text
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
        raise ValueError("not an address")
    _ = parts.port  # raises ValueError when it is not a number
    path = parts.path.split("/web")[0].rstrip("/")
    return f"{parts.scheme}://{parts.netloc}{path}"


def is_this_machine(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def docker_gateway(table: str = "/proc/net/route") -> str | None:
    """The machine Docker runs on, as seen from inside a container."""
    try:
        lines = Path(table).read_text().splitlines()[1:]
    except OSError:
        return None
    for line in lines:
        columns = line.split()
        if len(columns) > 2 and columns[1] == "00000000":
            return str(ipaddress.ip_address(struct.pack("<I", int(columns[2], 16))))
    return None


async def look_at(url: str, http: httpx.AsyncClient | None = None) -> dict | None:
    client = JellyfinClient(url, http=http)
    try:
        info = await client.public_info()
    except JellyfinUnreachable:
        return None
    finally:
        if http is None:
            await client.http.aclose()
    name = info.get("ServerName") or "Jellyfin"
    # In Docker, a Jellyfin nobody named calls itself like its container: 257744e991ad.
    if re.fullmatch(r"[0-9a-f]{12}", name):
        name = "Jellyfin"
    return {"url": url, "name": name, "version": info["Version"], "id": info["Id"]}


async def find_jellyfin(browser_host: str | None) -> list[dict]:
    """Jellyfin servers on this machine. The address the browser used comes first: it is the one that
    keeps working when Docker's own addresses change."""
    hosts: list[str] = []
    if browser_host and not is_this_machine(browser_host):
        hosts.append(browser_host)
    hosts += ["host.docker.internal", "jellyfin"]
    gateway = docker_gateway()
    if gateway:
        hosts.append(gateway)
    hosts = list(dict.fromkeys(hosts))
    async with httpx.AsyncClient(timeout=2) as http:
        urls = [f"http://{h}" + (f":{p}" if p != 80 else "") for h in hosts for p in JELLYFIN_PORTS]
        answers = await asyncio.gather(*(look_at(url, http) for url in urls))
    found: dict[str, dict] = {}
    for answer in answers:
        if answer is not None:
            found.setdefault(answer["id"], answer)
    return list(found.values())


# ----- music folder -----


def _look_at_folder(folder: Path) -> dict:
    if not folder.is_dir():
        return {"exists": False, "writable": False, "folders": 0}
    try:
        folders = sum(1 for e in os.scandir(folder) if e.is_dir() and not e.name.startswith((".", "@", "#")))
    except OSError:
        return {"exists": True, "writable": False, "folders": 0}
    try:
        with tempfile.NamedTemporaryFile(dir=folder, prefix=".jade-test-"):
            writable = True
    except OSError:
        writable = False
    return {"exists": True, "writable": writable, "folders": folders}


def _compare(music_dir: Path, paths: list[str], libraries: list[str]) -> tuple[int, str | None]:
    """How many of Jellyfin's songs are in our folder, and the part of the path that is one level too much:
    with /volume1 given instead of /volume1/music, albums would land outside the library."""
    mapper = PathMapper(music_dir)
    found = sum(1 for p in paths if mapper.local(p) is not None)
    if mapper.prefix is not None:
        for library in libraries:
            parts = PurePosixPath(library).parts
            if len(parts) > len(mapper.prefix) and parts[: len(mapper.prefix)] == mapper.prefix:
                return found, "/".join(parts[len(mapper.prefix) :])
    return found, None


async def check_music(state: SetupState) -> dict:
    """`status`: ok, new (nothing on either side), missing, readonly, empty, different, too_high, or
    unchecked (Jellyfin did not answer)."""
    folder = state.settings.music_dir
    report = await asyncio.to_thread(_look_at_folder, folder)
    report |= {"songs": 0, "checked": 0, "matching": 0, "inside": None}
    if not report["exists"]:
        return report | {"status": "missing"}
    if not report["writable"]:
        return report | {"status": "readonly"}
    client = state.jellyfin()
    try:
        songs, paths = await client.sample_songs()
        libraries = await client.music_folders()
    except JellyfinError:
        return report | {"status": "unchecked"}
    finally:
        await client.http.aclose()
    matching, inside = await asyncio.to_thread(_compare, folder, paths, libraries)
    report |= {"songs": songs, "checked": len(paths), "matching": matching, "inside": inside}
    if not songs:
        status = "new" if not report["folders"] else "unchecked"
    elif inside:
        status = "too_high"
    elif matching:
        status = "ok"
    else:
        status = "different" if report["folders"] else "empty"
    return report | {"status": status}


# ----- Soulseek -----


def slskd_managed(settings: Settings) -> bool:
    """slskd shares its folder with us (install/docker-compose.yml): the page can write its configuration."""
    return settings.slskd_config_dir.is_dir()


def write_slskd_config(settings: Settings, api_key: str, username: str = "", password: str = "") -> None:
    """slskd.yml, written as JSON (which is also YAML). slskd notices the change by itself."""
    config = {
        "soulseek": {"username": username, "password": password},
        "directories": {"downloads": "/downloads"},
        "web": {
            "authentication": {
                "username": "slskd",
                # slskd's own page is not published: nobody signs in there, but never leave the default password.
                "password": secrets.token_urlsafe(24),
                "api_keys": {"jade": {"key": api_key, "role": "administrator", "cidr": "0.0.0.0/0,::/0"}},
            }
        },
    }
    write_private(settings.slskd_config_dir / "slskd.yml", json.dumps(config, indent=2))


def slskd_account(settings: Settings) -> str:
    """The Soulseek name in use, if this page wrote it."""
    try:
        return json.loads((settings.slskd_config_dir / "slskd.yml").read_text())["soulseek"]["username"] or ""
    except (OSError, ValueError, KeyError, TypeError):
        return ""


async def connect_soulseek(state: SetupState, username: str, password: str) -> None:
    key = state.value("slskd_api_key") or secrets.token_hex(24)
    await asyncio.to_thread(write_slskd_config, state.settings, key, username, password)
    state.values |= {"slskd_enabled": True, "slskd_api_key": key}


async def soulseek_status(state: SetupState) -> str:
    """connected, connecting, or unreachable (slskd is not running)."""
    client = SlskdClient(state.settings.slskd_url, state.value("slskd_api_key"))
    try:
        server = await client.server_state()
        if server.get("isLoggedIn"):
            return "connected"
        if not (server.get("isConnecting") or server.get("isLoggingIn") or server.get("isConnected")):
            await client.connect()
        return "connecting"
    except SlskdError:
        return "unreachable"
    finally:
        await client.http.aclose()


async def turn_soulseek_off(state: SetupState) -> None:
    if slskd_managed(state.settings):
        key = state.value("slskd_api_key") or secrets.token_hex(24)
        await asyncio.to_thread(write_slskd_config, state.settings, key)
        state.values["slskd_api_key"] = key
    state.values["slskd_enabled"] = False
