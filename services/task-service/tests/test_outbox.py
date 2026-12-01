import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import aio_pika
import pytest
from tortoise.contrib.fastapi import RegisterTortoise
from tortoise.transactions import in_transaction

from app.main import MODELS
from app.outbox import OutboxEvent, OutboxRelay, record_event
from tests.conftest import TEST_SETTINGS


class FakeExchange:
    def __init__(self, fail_after: int | None = None) -> None:
        self.sent: list[tuple[str, aio_pika.Message]] = []
        self.fail_after = fail_after

    async def publish(self, message: aio_pika.Message, routing_key: str) -> None:
        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            raise ConnectionError("broker unreachable")
        self.sent.append((routing_key, message))


@pytest.fixture(autouse=True)
async def db() -> AsyncIterator[None]:
    async with RegisterTortoise(
        db_url=TEST_SETTINGS.database_url, modules=MODELS, generate_schemas=True
    ):
        yield


async def record(count: int) -> list[OutboxEvent]:
    return [await record_event(f"test.event{i}", {"n": i}, actor_id=1) for i in range(count)]


async def test_event_is_rolled_back_with_the_transaction() -> None:
    with pytest.raises(RuntimeError):
        async with in_transaction():
            await record_event("test.event", {"n": 1})
            raise RuntimeError("the change fails")
    assert await OutboxEvent.all().count() == 0


async def test_relay_publishes_pending_events_in_order() -> None:
    events = await record(3)
    exchange = FakeExchange()

    assert await OutboxRelay(None).publish_pending(exchange) == 3

    assert [key for key, _ in exchange.sent] == ["test.event0", "test.event1", "test.event2"]
    _, message = exchange.sent[0]
    body: dict[str, Any] = json.loads(message.body)
    assert body["event_id"] == message.message_id == str(events[0].event_id)
    assert body["event"] == "test.event0" and body["data"] == {"n": 0}
    assert message.delivery_mode == aio_pika.DeliveryMode.PERSISTENT
    assert await OutboxEvent.filter(published_at=None).count() == 0
    assert await OutboxRelay(None).publish_pending(exchange) == 0  # nothing left


async def test_broker_outage_keeps_events_until_it_comes_back() -> None:
    await record(3)
    relay = OutboxRelay(None)

    with pytest.raises(ConnectionError):
        await relay.publish_pending(FakeExchange(fail_after=1))
    pending = await OutboxEvent.filter(published_at=None).order_by("id")
    assert [e.routing_key for e in pending] == ["test.event1", "test.event2"]
    assert pending[0].attempts == 1 and "broker unreachable" in (pending[0].last_error or "")
    assert pending[1].attempts == 0  # order is kept: nothing after the failure is tried

    exchange = FakeExchange()
    assert await relay.publish_pending(exchange) == 2
    assert [key for key, _ in exchange.sent] == ["test.event1", "test.event2"]


async def test_published_events_are_purged_after_retention() -> None:
    old, recent, pending = await record(3)
    now = datetime.now(UTC)
    await OutboxEvent.filter(id=old.id).update(published_at=now - timedelta(days=2))
    await OutboxEvent.filter(id=recent.id).update(published_at=now)

    assert await OutboxRelay(None).purge_published() == 1
    assert {e.id for e in await OutboxEvent.all()} == {recent.id, pending.id}
