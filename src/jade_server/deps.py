"""FastAPI dependencies: services, database session, signed-in user."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from jade_server.models import User, utcnow
from jade_server.security import InvalidToken, read_token
from jade_server.worker import Services, Worker

bearer = HTTPBearer(auto_error=False)


def api_error(status: int, code: str, message: str, **extra) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, **extra})


def get_services(request: Request) -> Services:
    return request.app.state.services


def get_worker(request: Request) -> Worker:
    return request.app.state.worker


async def get_session(services: Annotated[Services, Depends(get_services)]) -> AsyncIterator[AsyncSession]:
    async with services.sessions() as session:
        yield session


async def current_user(
    services: Annotated[Services, Depends(get_services)],
    session: Annotated[AsyncSession, Depends(get_session)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> User:
    if credentials is None:
        raise api_error(401, "not_signed_in", "Sign in first")
    try:
        user_id = read_token(credentials.credentials, services.settings.signing_key)
    except InvalidToken as error:
        raise api_error(401, "invalid_token", "Your session has expired, sign in again") from error
    user = await session.get(User, user_id)
    if user is None:
        raise api_error(401, "invalid_token", "Your session has expired, sign in again")
    user.last_seen = utcnow()
    await session.commit()
    return user


ServicesDep = Annotated[Services, Depends(get_services)]
WorkerDep = Annotated[Worker, Depends(get_worker)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]
UserDep = Annotated[User, Depends(current_user)]
