"""Jade-Server's own access tokens, issued after a successful Jellyfin login."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import jwt

ALGORITHM = "HS256"


class InvalidToken(Exception):
    pass


def issue_token(user_id: str, key: str, days: int, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    payload = {"sub": user_id, "iat": int(now.timestamp()), "exp": int((now + timedelta(days=days)).timestamp())}
    return jwt.encode(payload, key, algorithm=ALGORITHM)


def read_token(token: str, key: str) -> str:
    try:
        payload = jwt.decode(token, key, algorithms=[ALGORITHM], options={"require": ["sub", "exp"]})
    except jwt.PyJWTError as error:
        raise InvalidToken(str(error)) from error
    return payload["sub"]
