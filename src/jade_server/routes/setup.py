"""The setup page (/setup) and what it asks the server."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from jade_server import __version__, setup
from jade_server.clients.jellyfin import (
    InvalidCredentials,
    JellyfinClient,
    JellyfinError,
    JellyfinUnreachable,
    NotAdministrator,
)
from jade_server.deps import api_error
from jade_server.setup import SetupState

WEB = Path(__file__).parent.parent / "web"
COOKIE = "jade_setup"

FORMATS = {"quality": "flac,mp3-320", "space": "mp3-320,mp3-v0,m4a"}

router = APIRouter()


def get_state(request: Request) -> SetupState:
    return request.app.state.setup


StateDep = Annotated[SetupState, Depends(get_state)]


def allowed(request: Request, state: StateDep) -> SetupState:
    if state.settings.set_by_environment:
        raise api_error(409, "set_by_environment", "This server is configured with its .env file")
    if not state.allows(request.cookies.get(COOKIE)):
        raise api_error(401, "locked", "Sign in as a Jellyfin administrator first")
    return state


OpenDep = Annotated[SetupState, Depends(allowed)]


class SignIn(BaseModel):
    username: str = Field(min_length=1, max_length=200)
    password: str = Field(default="", max_length=500)


class Address(BaseModel):
    url: str = Field(min_length=1, max_length=500)


class JellyfinSignIn(SignIn, Address):
    pass


class JellyfinKey(Address):
    key: str = Field(min_length=8, max_length=200)


class SoulseekAccount(BaseModel):
    username: str = Field(min_length=1, max_length=30)
    password: str = Field(min_length=1, max_length=200)


class Finish(BaseModel):
    formats: Literal["quality", "space"] | None = None
    timezone: str | None = Field(default=None, max_length=64)


@router.get("/setup", include_in_schema=False)
async def page() -> FileResponse:
    return FileResponse(WEB / "setup.html", headers={"Cache-Control": "no-cache"})


@router.get("/setup/api/state")
async def state_now(request: Request, state: StateDep) -> dict:
    settings = state.settings
    if settings.set_by_environment:
        mode = "environment"
    elif state.first_time:
        mode = "first"
    else:
        mode = "open" if state.allows(request.cookies.get(COOKIE)) else "locked"
    answer = {"mode": mode, "version": __version__}
    if mode in ("environment", "locked"):
        return answer
    raw = state.value("preferred_formats_raw")
    return answer | {
        "jellyfin": {
            "ready": bool(state.value("jellyfin_api_key")),
            "url": state.value("jellyfin_url") if state.value("jellyfin_api_key") else None,
            "name": state.jellyfin_name,
        },
        "import": {"mounted": settings.import_mount.is_dir()},
        "soulseek": {
            "available": setup.slskd_managed(settings),
            "enabled": bool(state.values.get("slskd_enabled", not state.first_time and settings.slskd_enabled)),
            "account": setup.slskd_account(settings),
        },
        "formats": next((name for name, value in FORMATS.items() if value == raw), None),
    }


@router.post("/setup/api/unlock")
async def unlock(body: SignIn, state: StateDep, response: Response) -> dict:
    """On a server already running: an administrator of its Jellyfin opens the page again."""
    if state.settings.set_by_environment:
        raise api_error(409, "set_by_environment", "This server is configured with its .env file")
    client = JellyfinClient(state.settings.jellyfin_url)
    try:
        account = await client.authenticate(body.username, body.password)
    except InvalidCredentials as error:
        raise api_error(401, "invalid_credentials", "Wrong Jellyfin username or password") from error
    except JellyfinUnreachable as error:
        raise api_error(503, "jellyfin_unreachable", "Jade-Server cannot reach Jellyfin") from error
    finally:
        await client.http.aclose()
    if not account.is_admin:
        raise api_error(403, "not_administrator", "This account is not an administrator")
    response.set_cookie(
        COOKIE, state.new_session(), max_age=setup.SESSION_SECONDS, httponly=True, samesite="strict", path="/setup"
    )
    return {"ok": True}


# ----- 1. Jellyfin -----


@router.get("/setup/api/jellyfin/search")
async def search_jellyfin(request: Request, state: OpenDep) -> dict:
    return {"servers": await setup.find_jellyfin(request.url.hostname)}


async def _jellyfin_at(text: str) -> dict:
    try:
        url = setup.clean_url(text)
    except ValueError as error:
        raise api_error(422, "bad_address", "This is not an address") from error
    if setup.is_this_machine(setup.urlsplit(url).hostname or ""):
        # Inside the container "localhost" is the container itself.
        raise api_error(422, "localhost", "Use the address of the machine, not localhost")
    found = await setup.look_at(url)
    if found is None:
        raise api_error(503, "jellyfin_unreachable", "No Jellyfin answers at this address")
    return found


@router.post("/setup/api/jellyfin/check")
async def check_jellyfin(body: Address, state: OpenDep) -> dict:
    return await _jellyfin_at(body.url)


@router.post("/setup/api/jellyfin/sign-in")
async def sign_in_jellyfin(body: JellyfinSignIn, state: OpenDep) -> dict:
    """The password is used once, to make the API key, and never kept."""
    found = await _jellyfin_at(body.url)
    client = JellyfinClient(found["url"])
    try:
        account, key = await client.create_api_key(body.username, body.password)
    except InvalidCredentials as error:
        raise api_error(401, "invalid_credentials", "Wrong Jellyfin username or password") from error
    except NotAdministrator as error:
        raise api_error(403, "not_administrator", "This account is not an administrator") from error
    except JellyfinUnreachable as error:
        raise api_error(503, "jellyfin_unreachable", "Jellyfin stopped answering") from error
    except JellyfinError as error:
        raise api_error(502, "no_api_key", str(error)) from error
    finally:
        await client.http.aclose()
    return _keep(state, found, key, account)


@router.post("/setup/api/jellyfin/key")
async def use_jellyfin_key(body: JellyfinKey, state: OpenDep) -> dict:
    """For who signs in to Jellyfin without a password (single sign-on): a key made by hand."""
    found = await _jellyfin_at(body.url)
    client = JellyfinClient(found["url"], body.key.strip())
    try:
        await client.music_folders()
    except InvalidCredentials as error:
        raise api_error(401, "invalid_key", "Jellyfin does not accept this key") from error
    except JellyfinError as error:
        raise api_error(503, "jellyfin_unreachable", "Jellyfin stopped answering") from error
    finally:
        await client.http.aclose()
    return _keep(state, found, body.key.strip(), None)


def _keep(state: SetupState, found: dict, key: str, account: str | None) -> dict:
    state.values |= {"jellyfin_url": found["url"], "jellyfin_api_key": key}
    state.jellyfin_name = found["name"]
    if state.first_time:
        state.remember()
    return {"name": found["name"], "account": account}


# ----- 2. Music -----


@router.get("/setup/api/music")
async def music(state: OpenDep) -> dict:
    return await setup.check_music(state)


# ----- 3. Sources -----


@router.post("/setup/api/soulseek")
async def soulseek(body: SoulseekAccount, state: OpenDep) -> dict:
    if not setup.slskd_managed(state.settings):
        raise api_error(409, "no_slskd", "slskd is not part of this installation")
    await setup.connect_soulseek(state, body.username.strip(), body.password)
    return {"ok": True}


@router.get("/setup/api/soulseek")
async def soulseek_now(state: OpenDep) -> dict:
    return {"status": await setup.soulseek_status(state)}


@router.delete("/setup/api/soulseek")
async def no_soulseek(state: OpenDep) -> dict:
    await setup.turn_soulseek_off(state)
    return {"ok": True}


# ----- 4. Done -----


@router.post("/setup/api/finish")
async def finish(body: Finish, state: OpenDep, background: BackgroundTasks) -> dict:
    if not state.value("jellyfin_api_key"):
        raise api_error(409, "no_jellyfin", "Connect Jellyfin first")
    if state.first_time and not state.values.get("slskd_enabled"):
        await setup.turn_soulseek_off(state)
    values = {**state.settings.saved(), **state.values}
    if body.formats:
        values["preferred_formats_raw"] = FORMATS[body.formats]
    if body.timezone:
        try:
            ZoneInfo(body.timezone)
        except (ValueError, OSError, KeyError):
            pass
        else:
            values["timezone"] = body.timezone
    state.settings.save(values)
    state.draft_path.unlink(missing_ok=True)
    # After the answer has left: the server with the new settings takes the place of this one.
    background.add_task(state.restart)
    return {"ok": True}
