"""In-process fan-out of request updates to the app's Server-Sent Events streams."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any


@dataclass(eq=False)
class Subscriber:
    user_id: str
    is_admin: bool
    queue: asyncio.Queue


class EventBroker:
    def __init__(self) -> None:
        self._subscribers: set[Subscriber] = set()

    def subscribe(self, user_id: str, is_admin: bool) -> Subscriber:
        subscriber = Subscriber(user_id, is_admin, asyncio.Queue(maxsize=200))
        self._subscribers.add(subscriber)
        return subscriber

    def unsubscribe(self, subscriber: Subscriber) -> None:
        self._subscribers.discard(subscriber)

    def publish(self, owner_id: str, event: str, data: dict[str, Any]) -> None:
        """Sends to the request's owner and to every admin."""
        for subscriber in list(self._subscribers):
            if subscriber.user_id == owner_id or subscriber.is_admin:
                try:
                    subscriber.queue.put_nowait((event, data))
                except asyncio.QueueFull:
                    pass  # a stalled client misses updates; it reloads the list when it reconnects
