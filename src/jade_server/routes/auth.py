from __future__ import annotations

import shutil

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from jade_server import __version__
from jade_server.clients.jellyfin import InvalidCredentials, JellyfinUnreachable
from jade_server.clients.slskd import SlskdError
from jade_server.deps import ServicesDep, SessionDep, UserDep, api_error
from jade_server.models import Source, User, utcnow
from jade_server.security import issue_token

router = APIRouter()


class LoginBody(BaseModel):
    username: str
    password: str = ""


class TokenLoginBody(BaseModel):
    token: str = Field(min_length=8, max_length=512)


def user_json(user: User) -> dict:
    return {"id": user.id, "name": user.name, "isAdmin": user.is_admin}


@router.get("/health")
async def health(request: Request, services: ServicesDep) -> dict:
    settings = services.settings
    jellyfin_ok = await services.jellyfin.ping()
    sources = []
    if settings.import_dir is not None:
        import_ok = settings.import_dir.is_dir()
        sources.append({"id": Source.IMPORT, "name": Source.NAMES[Source.IMPORT], "ok": import_ok})
    slskd_status = "disabled"
    if settings.slskd_enabled:
        slskd_ok = await services.slskd.ping()
        slskd_status = "ok" if slskd_ok else "unreachable"
        sources.append({"id": Source.SOULSEEK, "name": Source.NAMES[Source.SOULSEEK], "ok": slskd_ok})
    return {
        "name": "Jade-Server",
        "version": __version__,
        "jellyfin": "ok" if jellyfin_ok else "unreachable",
        "slskd": slskd_status,  # kept for apps older than 1.3
        "sources": sources,
        "bridge": getattr(getattr(request.app.state, "bridge", None), "status", "off"),
    }


@router.get("/identity")
async def identity(request: Request, nonce: str = Query(pattern="^[0-9a-f]{32,128}$")) -> dict:
    """Answers the app's challenge, so it knows this is its own server before sending any access here."""
    bridge = getattr(request.app.state, "bridge", None)
    if bridge is None:
        raise api_error(404, "bridge_off", "The bridge is turned off on this server (JADE_BRIDGE_ENABLED)")
    return {"name": "Jade-Server", "proof": bridge.prove(nonce)}


@router.get("/bridge")
async def bridge_info(request: Request, user: UserDep) -> dict:
    """What the app keeps (at home) to reach this server and Jellyfin from outside through iroh."""
    bridge = getattr(request.app.state, "bridge", None)
    if bridge is None:
        raise api_error(404, "bridge_off", "The bridge is turned off on this server (JADE_BRIDGE_ENABLED)")
    return bridge.info()


@router.get("/status")
async def status(services: ServicesDep, user: UserDep) -> dict:
    """What works right now, for the bar on top of Requests: Soulseek, Jellyfin, space on disk."""
    settings = services.settings
    soulseek = {"enabled": settings.slskd_enabled, "reachable": False, "loggedIn": False}
    if settings.slskd_enabled:
        try:
            state = await services.slskd.server_state()
        except SlskdError:
            pass
        else:
            soulseek["reachable"] = True
            soulseek["loggedIn"] = bool(state.get("isLoggedIn"))
    try:
        free = shutil.disk_usage(settings.music_dir).free
    except OSError:
        free = None
    return {
        "soulseek": soulseek,
        "jellyfin": {"reachable": await services.jellyfin.ping()},
        "disk": {"freeBytes": free},
    }


@router.post("/auth/login")
async def login(body: LoginBody, services: ServicesDep, session: SessionDep) -> dict:
    try:
        account = await services.jellyfin.authenticate(body.username, body.password)
    except InvalidCredentials as error:
        raise api_error(401, "invalid_credentials", "Wrong Jellyfin username or password") from error
    except JellyfinUnreachable as error:
        raise api_error(503, "jellyfin_unreachable", "Jade-Server cannot reach Jellyfin") from error
    return await _sign_in(account, services, session)


@router.post("/auth/jellyfin")
async def login_with_jellyfin_token(body: TokenLoginBody, services: ServicesDep, session: SessionDep) -> dict:
    """Sign in with the Jellyfin session the app already has, so nobody types a password twice."""
    try:
        account = await services.jellyfin.user_from_token(body.token)
    except InvalidCredentials as error:
        raise api_error(401, "invalid_credentials", "This Jellyfin session is not valid on this server") from error
    except JellyfinUnreachable as error:
        raise api_error(503, "jellyfin_unreachable", "Jade-Server cannot reach Jellyfin") from error
    return await _sign_in(account, services, session)


async def _sign_in(account, services: ServicesDep, session: SessionDep) -> dict:
    user = await session.get(User, account.id)
    if user is None:
        user = User(id=account.id, name=account.name, is_admin=account.is_admin)
        session.add(user)
    user.name, user.is_admin, user.last_seen = account.name, account.is_admin, utcnow()
    await session.commit()
    token = issue_token(user.id, services.settings.signing_key, services.settings.token_days)
    return {"token": token, "user": user_json(user)}


@router.get("/auth/me")
async def me(user: UserDep) -> dict:
    return user_json(user)
