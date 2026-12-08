"""Domain events over RabbitMQ (topic exchange ``taskflow.events``).

Event envelope::

    {"event_id": "<uuid4>", "event": "task.created", "occurred_at": "<iso8601>",
     "actor_id": 1, "data": {...}}

Delivery is *at least once*:

- publishers never talk to the broker from a request: they store the event in a
  transactional outbox (``app/outbox.py``) and a relay publishes it, retrying while the
  broker is unreachable;
- a consumer that fails on a message sends it to ``<queue>.retry``, where it waits
  ``RETRY_DELAY_MS`` before coming back to ``<queue>``. After ``MAX_ATTEMPTS`` failures
  it is parked in ``<queue>.dlq`` for a human to inspect. A malformed event (body that
  is not a JSON object, or a handler raising ``ValueError``) is parked at once: retrying
  it would fail the same way.

A message can therefore arrive twice: handlers must be idempotent, using ``event_id``
to discard duplicates when needed.
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import aio_pika
from aio_pika.abc import AbstractExchange, AbstractIncomingMessage, AbstractRobustConnection

EXCHANGE_NAME = "taskflow.events"
RETRY_DELAY_MS = 5_000
MAX_ATTEMPTS = 4  # first delivery + 3 retries

# headers set on a message diverted to the retry or dead-letter queue
FAILED_ATTEMPTS_HEADER = "x-failed-attempts"
ROUTING_KEY_HEADER = "x-original-routing-key"
LAST_ERROR_HEADER = "x-last-error"

logger = logging.getLogger(__name__)

EventHandler = Callable[[str, dict[str, Any]], Awaitable[None]]
Publish = Callable[[aio_pika.Message, str], Awaitable[Any]]


def build_event(routing_key: str, data: dict[str, Any], actor_id: int | None) -> dict[str, Any]:
    return {
        "event_id": str(uuid4()),
        "event": routing_key,
        "occurred_at": datetime.now(UTC).isoformat(),
        "actor_id": actor_id,
        "data": data,
    }


def encode_event(event: dict[str, Any]) -> bytes:
    return json.dumps(event, default=str).encode()


def event_message(
    body: bytes, *, message_id: str | None = None, headers: dict[str, Any] | None = None
) -> aio_pika.Message:
    return aio_pika.Message(
        body=body,
        content_type="application/json",
        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
        message_id=message_id,
        headers=headers or {},
    )


async def connect_with_retry(
    url: str, *, attempts: int = 10, delay: float = 3.0
) -> AbstractRobustConnection:
    for attempt in range(1, attempts + 1):
        try:
            return await aio_pika.connect_robust(url)
        except (ConnectionError, OSError, aio_pika.exceptions.AMQPError) as exc:
            if attempt == attempts:
                raise
            logger.warning("RabbitMQ not ready (%s), retry %d/%d", exc, attempt, attempts)
            await asyncio.sleep(delay)
    raise RuntimeError("unreachable")


async def declare_exchange(connection: AbstractRobustConnection) -> AbstractExchange:
    # publisher confirms (aio-pika's default): publish() returns once the broker has the message
    channel = await connection.channel(publisher_confirms=True)
    return await channel.declare_exchange(EXCHANGE_NAME, aio_pika.ExchangeType.TOPIC, durable=True)


def retry_queue(queue_name: str) -> str:
    return f"{queue_name}.retry"


def dead_letter_queue(queue_name: str) -> str:
    return f"{queue_name}.dlq"


def make_dispatcher(
    queue_name: str,
    handler: EventHandler,
    publish: Publish,
    *,
    max_attempts: int = MAX_ATTEMPTS,
) -> Callable[[AbstractIncomingMessage], Awaitable[None]]:
    """Build the consumer callback: run ``handler``, then ack, retry or dead-letter.

    ``publish(message, routing_key)`` sends to the default exchange, which routes by queue
    name: a retried message goes back to this consumer only, not to the other subscribers
    of the event.
    """

    async def divert(
        message: AbstractIncomingMessage, routing_key: str, failures: int, error: Exception
    ) -> None:
        retry = failures < max_attempts and not isinstance(error, ValueError)
        target = retry_queue(queue_name) if retry else dead_letter_queue(queue_name)
        headers = {
            **(message.headers or {}),
            ROUTING_KEY_HEADER: routing_key,
            FAILED_ATTEMPTS_HEADER: failures,
            LAST_ERROR_HEADER: repr(error)[:500],
        }
        await publish(
            event_message(message.body, message_id=message.message_id, headers=headers), target
        )
        if retry:
            logger.warning(
                "Event %s failed (attempt %d/%d), retry in %d ms: %r",
                routing_key,
                failures,
                max_attempts,
                RETRY_DELAY_MS,
                error,
            )
        else:
            logger.error(
                "Event %s parked in %s after %d attempt(s): %r",
                routing_key,
                target,
                failures,
                error,
            )

    async def on_message(message: AbstractIncomingMessage) -> None:
        headers = message.headers or {}
        # a message coming back from the retry queue was re-routed by queue name
        routing_key = str(headers.get(ROUTING_KEY_HEADER) or message.routing_key or "")
        failures = int(headers.get(FAILED_ATTEMPTS_HEADER) or 0)  # type: ignore[arg-type]
        try:
            # ValueError covers JSONDecodeError and UnicodeDecodeError: never retried
            event = json.loads(message.body)
            if not isinstance(event, dict):
                raise ValueError("event is not a JSON object")
            await handler(routing_key or str(event.get("event", "")), event)
        except Exception as exc:
            try:
                await divert(message, routing_key, failures + 1, exc)
            except Exception:
                # broker trouble: leave the message unacked, RabbitMQ redelivers it
                logger.exception("Could not divert event %s, it will be redelivered", routing_key)
                return
        await message.ack()

    return on_message


async def start_consumer(
    url: str,
    queue_name: str,
    routing_keys: Iterable[str],
    handler: EventHandler,
    *,
    retry_delay_ms: int = RETRY_DELAY_MS,
    max_attempts: int = MAX_ATTEMPTS,
) -> AbstractRobustConnection:
    """Bind a durable queue to the events exchange and dispatch messages to ``handler``.

    Also declares ``<queue>.retry`` (messages expire back into ``<queue>`` after
    ``retry_delay_ms``) and ``<queue>.dlq`` (messages that keep failing).
    """
    routing_keys = list(routing_keys)
    connection = await connect_with_retry(url)
    channel = await connection.channel(publisher_confirms=True)
    await channel.set_qos(prefetch_count=10)
    exchange = await channel.declare_exchange(
        EXCHANGE_NAME, aio_pika.ExchangeType.TOPIC, durable=True
    )
    queue = await channel.declare_queue(queue_name, durable=True)
    for key in routing_keys:
        await queue.bind(exchange, routing_key=key)
    await channel.declare_queue(
        retry_queue(queue_name),
        durable=True,
        arguments={
            "x-message-ttl": retry_delay_ms,
            "x-dead-letter-exchange": "",  # default exchange: routes by queue name
            "x-dead-letter-routing-key": queue_name,
        },
    )
    await channel.declare_queue(dead_letter_queue(queue_name), durable=True)

    async def publish(message: aio_pika.Message, routing_key: str) -> None:
        await channel.default_exchange.publish(message, routing_key=routing_key)

    await queue.consume(make_dispatcher(queue_name, handler, publish, max_attempts=max_attempts))
    logger.info("Consuming %s on queue %s", routing_keys, queue_name)
    return connection
