"""Case queue: Azure Service Bus in Azure, an in-process asyncio queue locally.

Messages carry the case ID only. The queue's maxDeliveryCount (5) moves a
message to the dead-letter queue after repeated failures; the worker marks
the case for intake staff on its last attempt, so no case is silently lost.
"""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable

from app.config import Settings
from app.models import CaseMessage

logger = logging.getLogger(__name__)

Handler = Callable[[CaseMessage, int], Awaitable[None]]  # (message, delivery attempt)


class Publisher(ABC):
    @abstractmethod
    async def send(self, msg: CaseMessage) -> None: ...

    async def close(self) -> None:
        return None


class Consumer(ABC):
    @abstractmethod
    async def run(self, handler: Handler, stop: asyncio.Event) -> None: ...


# ------------------------------------------------------------------ local ----
class LocalQueue(Publisher, Consumer):
    def __init__(self, max_delivery: int = 5) -> None:
        self._q: asyncio.Queue[tuple[CaseMessage, int]] = asyncio.Queue()
        self.max_delivery = max_delivery
        self.dead_letters: list[CaseMessage] = []

    async def send(self, msg: CaseMessage) -> None:
        await self._q.put((msg, 1))

    async def run(self, handler: Handler, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                msg, attempt = await asyncio.wait_for(self._q.get(), timeout=0.5)
            except TimeoutError:
                continue
            try:
                await handler(msg, attempt)
            except Exception:
                logger.exception("case.failed", extra={"case_id": msg.case_id, "attempt": attempt})
                if attempt >= self.max_delivery:
                    self.dead_letters.append(msg)
                else:
                    await asyncio.sleep(0.1 * attempt)
                    await self._q.put((msg, attempt + 1))


# ------------------------------------------------------------- service bus ----
class ServiceBusPublisher(Publisher):
    def __init__(self, namespace: str, queue: str) -> None:
        from azure.servicebus.aio import ServiceBusClient

        from app.platform.azure_clients import credential

        self._client = ServiceBusClient(namespace, credential())
        self._queue = queue

    async def send(self, msg: CaseMessage) -> None:
        from azure.servicebus import ServiceBusMessage

        async with self._client.get_queue_sender(self._queue) as sender:
            await sender.send_messages(ServiceBusMessage(msg.model_dump_json(), message_id=msg.case_id, content_type="application/json"))

    async def close(self) -> None:
        await self._client.close()


class ServiceBusConsumer(Consumer):
    def __init__(self, namespace: str, queue: str, max_delivery: int, concurrency: int = 4) -> None:
        self._namespace, self._queue = namespace, queue
        self.max_delivery = max_delivery
        self._sem = asyncio.Semaphore(concurrency)

    async def run(self, handler: Handler, stop: asyncio.Event) -> None:
        from azure.servicebus.aio import AutoLockRenewer, ServiceBusClient

        from app.platform.azure_clients import credential

        renewer = AutoLockRenewer(max_lock_renewal_duration=600)  # cases can take longer than the lock
        async with ServiceBusClient(self._namespace, credential()) as client:
            async with client.get_queue_receiver(self._queue, max_wait_time=5, auto_lock_renewer=renewer) as receiver:
                tasks: set[asyncio.Task] = set()
                while not stop.is_set():
                    batch = await receiver.receive_messages(max_message_count=4, max_wait_time=5)
                    for sb_msg in batch:
                        await self._sem.acquire()
                        task = asyncio.create_task(self._handle(receiver, sb_msg, handler))
                        tasks.add(task)
                        task.add_done_callback(tasks.discard)
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
        await renewer.close()

    async def _handle(self, receiver, sb_msg, handler: Handler) -> None:
        try:
            msg = CaseMessage.model_validate_json(str(sb_msg))
            await handler(msg, sb_msg.delivery_count + 1)
            await receiver.complete_message(sb_msg)
        except Exception:
            logger.exception("case.failed", extra={"delivery_count": sb_msg.delivery_count})
            await receiver.abandon_message(sb_msg)  # Service Bus dead-letters after maxDeliveryCount
        finally:
            self._sem.release()


def build_queue(settings: Settings) -> tuple[Publisher, Consumer | None]:
    if settings.servicebus_namespace:
        return (
            ServiceBusPublisher(settings.servicebus_namespace, settings.servicebus_queue),
            ServiceBusConsumer(settings.servicebus_namespace, settings.servicebus_queue, settings.queue_max_delivery),
        )
    q = LocalQueue(settings.queue_max_delivery)
    return q, q
