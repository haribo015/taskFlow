import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import aio_pika
import pytest

from app.messaging import (
    FAILED_ATTEMPTS_HEADER,
    LAST_ERROR_HEADER,
    ROUTING_KEY_HEADER,
    build_event,
    encode_event,
    make_dispatcher,
)

QUEUE = "some-service.events"


@dataclass
class FakeMessage:
    body: bytes
    routing_key: str
    headers: dict[str, Any] = field(default_factory=dict)
    message_id: str | None = None
    acked: bool = False

    async def ack(self) -> None:
        self.acked = True


class Recorder:
    def __init__(self, *, fail_with: Exception | None = None, publish_fails: bool = False):
        self.handled: list[tuple[str, dict[str, Any]]] = []
        self.published: list[tuple[str, aio_pika.Message]] = []
        self.fail_with = fail_with
        self.publish_fails = publish_fails

    async def handler(self, routing_key: str, event: dict[str, Any]) -> None:
        self.handled.append((routing_key, event))
        if self.fail_with is not None:
            raise self.fail_with

    async def publish(self, message: aio_pika.Message, routing_key: str) -> None:
        if self.publish_fails:
            raise ConnectionError("broker unreachable")
        self.published.append((routing_key, message))

    def dispatcher(self) -> Callable[[Any], Awaitable[None]]:
        return make_dispatcher(QUEUE, self.handler, self.publish, max_attempts=3)


def message(headers: dict[str, Any] | None = None, routing_key: str = "task.created"):
    event = build_event("task.created", {"id": 1}, actor_id=1)
    return FakeMessage(
        body=encode_event(event),
        routing_key=routing_key,
        headers=headers or {},
        message_id=event["event_id"],
    )


async def test_success_is_acked() -> None:
    recorder = Recorder()
    msg = message()
    await recorder.dispatcher()(msg)
    assert msg.acked
    assert recorder.handled[0][0] == "task.created"
    assert recorder.published == []


async def test_failure_goes_to_retry_queue() -> None:
    recorder = Recorder(fail_with=RuntimeError("database down"))
    msg = message()
    await recorder.dispatcher()(msg)

    assert msg.acked  # the copy in the retry queue replaces it
    target, copy = recorder.published[0]
    assert target == f"{QUEUE}.retry"
    assert copy.body == msg.body and copy.message_id == msg.message_id
    assert copy.delivery_mode == aio_pika.DeliveryMode.PERSISTENT
    assert copy.headers[FAILED_ATTEMPTS_HEADER] == 1
    assert copy.headers[ROUTING_KEY_HEADER] == "task.created"
    assert "database down" in str(copy.headers[LAST_ERROR_HEADER])


async def test_retried_message_keeps_its_routing_key() -> None:
    # back from the retry queue, RabbitMQ routed it by queue name
    recorder = Recorder()
    msg = message(
        {ROUTING_KEY_HEADER: "task.created", FAILED_ATTEMPTS_HEADER: 1}, routing_key=QUEUE
    )
    await recorder.dispatcher()(msg)
    assert msg.acked
    assert recorder.handled[0][0] == "task.created"


async def test_last_attempt_goes_to_dead_letter_queue() -> None:
    recorder = Recorder(fail_with=RuntimeError("still down"))
    msg = message({ROUTING_KEY_HEADER: "task.created", FAILED_ATTEMPTS_HEADER: 2}, QUEUE)
    await recorder.dispatcher()(msg)

    assert msg.acked
    target, copy = recorder.published[0]
    assert target == f"{QUEUE}.dlq"
    assert copy.headers[FAILED_ATTEMPTS_HEADER] == 3


@pytest.mark.parametrize(
    "body", [b"not json", b"\xff\xfe", json.dumps([1, 2]).encode()], ids=["text", "bytes", "list"]
)
async def test_malformed_message_is_dead_lettered_at_once(body: bytes) -> None:
    recorder = Recorder()
    msg = FakeMessage(body=body, routing_key="task.created")
    await recorder.dispatcher()(msg)

    assert msg.acked
    assert recorder.handled == []
    assert recorder.published[0][0] == f"{QUEUE}.dlq"


async def test_value_error_in_handler_is_not_retried() -> None:
    recorder = Recorder(fail_with=ValueError("invalid date"))
    await recorder.dispatcher()(message())
    assert recorder.published[0][0] == f"{QUEUE}.dlq"


async def test_message_stays_unacked_when_it_cannot_be_diverted() -> None:
    recorder = Recorder(fail_with=RuntimeError("database down"), publish_fails=True)
    msg = message()
    await recorder.dispatcher()(msg)
    assert not msg.acked  # RabbitMQ redelivers it once the channel is back
