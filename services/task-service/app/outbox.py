"""Transactional outbox: an event is stored with the change that causes it, then relayed.

A route calls ``record_event`` inside the database transaction that changes its data, so
the event exists if and only if the change is committed: a broker outage can no longer
lose it, and a failed request can no longer announce a change that did not happen.

``OutboxRelay`` runs in the background. It publishes pending events in order, with
publisher confirms, and marks them as published. While RabbitMQ is unreachable it backs
off and keeps trying; events wait in the table meanwhile. An event published but not yet
marked (crash, timeout) is published again: consumers deduplicate on ``event_id``.
"""

import asyncio
import contextlib
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import aio_pika
from fastapi import Request
from tortoise import fields
from tortoise.models import Model

from app.messaging import build_event, declare_exchange, encode_event, event_message

logger = logging.getLogger(__name__)


class OutboxEvent(Model):
    id = fields.BigIntField(primary_key=True)
    event_id = fields.UUIDField(unique=True)
    routing_key = fields.CharField(max_length=64)
    body = fields.TextField()  # JSON envelope, published as is
    created_at = fields.DatetimeField(auto_now_add=True)
    published_at = fields.DatetimeField(null=True, db_index=True)
    attempts = fields.IntField(default=0)
    last_error = fields.CharField(max_length=500, null=True)

    class Meta:
        table = "outbox_events"
        ordering = ["id"]


async def record_event(
    routing_key: str, data: dict[str, Any], *, actor_id: int | None = None
) -> OutboxEvent:
    """Store an event. Call it inside the transaction that changes the data."""
    event = build_event(routing_key, data, actor_id)
    return await OutboxEvent.create(
        event_id=event["event_id"], routing_key=routing_key, body=encode_event(event).decode()
    )


class Exchange(Protocol):
    async def publish(self, message: aio_pika.Message, routing_key: str) -> Any: ...


class OutboxRelay:
    """Publishes the outbox to RabbitMQ. Without a broker URL, events just accumulate."""

    def __init__(
        self,
        url: str | None,
        *,
        batch_size: int = 100,
        poll_interval: float = 2.0,
        max_backoff: float = 30.0,
        publish_timeout: float = 10.0,
        retention: timedelta = timedelta(days=1),
    ) -> None:
        self._url = url
        self._batch_size = batch_size
        self._poll_interval = poll_interval
        self._max_backoff = max_backoff
        self._publish_timeout = publish_timeout
        self._retention = retention
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._connection: aio_pika.abc.AbstractRobustConnection | None = None
        self._exchange: aio_pika.abc.AbstractExchange | None = None

    def notify(self) -> None:
        """Wake the relay after a commit, so the event goes out without waiting for a poll."""
        self._wake.set()

    async def start(self) -> None:
        if self._url is None:
            logger.warning("RABBITMQ_URL not set: events stay in the outbox, unpublished")
            return
        self._task = asyncio.create_task(self._run(), name="outbox-relay")

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        if self._connection is not None:
            await self._connection.close()

    async def publish_pending(self, exchange: Exchange) -> int:
        """Publish one batch in order; stop at the first failure so order is kept."""
        events = await OutboxEvent.filter(published_at=None).limit(self._batch_size)
        for event in events:
            message = event_message(event.body.encode(), message_id=str(event.event_id))
            try:
                await asyncio.wait_for(
                    exchange.publish(message, routing_key=event.routing_key),
                    self._publish_timeout,
                )
            except Exception as exc:
                event.attempts += 1
                event.last_error = repr(exc)[:500]
                await event.save(update_fields=["attempts", "last_error"])
                raise
            event.published_at = datetime.now(UTC)
            await event.save(update_fields=["published_at"])
        return len(events)

    async def purge_published(self) -> int:
        cutoff = datetime.now(UTC) - self._retention
        return await OutboxEvent.filter(published_at__lt=cutoff).delete()

    async def _connect(self) -> aio_pika.abc.AbstractExchange:
        if self._exchange is None:
            assert self._url is not None
            if self._connection is not None:  # connected, but the exchange declaration failed
                await self._connection.close()
                self._connection = None
            # robust connection: once connected, aio-pika reconnects and restores the channel
            self._connection = await aio_pika.connect_robust(self._url, timeout=10)
            self._exchange = await declare_exchange(self._connection)
            logger.info("Outbox relay connected to RabbitMQ")
        return self._exchange

    async def _run(self) -> None:
        backoff = 1.0
        while True:
            self._wake.clear()  # before the pass: a commit during it triggers another one
            try:
                exchange = await self._connect()
                while await self.publish_pending(exchange) == self._batch_size:
                    pass
                await self.purge_published()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Outbox relay: %r, next try in %.0f s", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, self._max_backoff)
                continue
            backoff = 1.0
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self._poll_interval)


def get_outbox_relay(request: Request) -> OutboxRelay:
    return request.app.state.outbox_relay
