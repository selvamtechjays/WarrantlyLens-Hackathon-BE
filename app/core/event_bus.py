"""In-process publish/subscribe used to push live updates to dashboards and mechanic sessions.

Topics:
  * ``dashboard``            every audit event (manager dashboard live timeline)
  * ``mechanic:<uuid>``      notifications for a specific mechanic (e.g. manager decisions)

For multi-instance deployments swap this for Redis pub/sub or Google Cloud Pub/Sub; the
interface (publish / subscribe) stays the same.
"""

import asyncio
import contextlib
import logging
from collections import defaultdict
from collections.abc import AsyncIterator
from typing import Any

logger = logging.getLogger(__name__)

DASHBOARD_TOPIC = "dashboard"


def mechanic_topic(mechanic_id: Any) -> str:
    return f"mechanic:{mechanic_id}"


class EventBus:
    def __init__(self, max_queue_size: int = 500) -> None:
        self._subscribers: dict[str, set[asyncio.Queue]] = defaultdict(set)
        self._max_queue_size = max_queue_size

    def publish(self, topic: str, message: dict) -> None:
        for queue in list(self._subscribers.get(topic, ())):
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                logger.warning("Dropping event for slow subscriber on topic %s", topic)

    @contextlib.asynccontextmanager
    async def subscribe(self, topic: str) -> AsyncIterator[asyncio.Queue]:
        queue: asyncio.Queue = asyncio.Queue(maxsize=self._max_queue_size)
        self._subscribers[topic].add(queue)
        try:
            yield queue
        finally:
            self._subscribers[topic].discard(queue)


event_bus = EventBus()
