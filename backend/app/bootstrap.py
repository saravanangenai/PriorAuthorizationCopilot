"""Shared start-up for the BFF and the worker (same code, two App Service apps)."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from dataclasses import dataclass, field

from app.config import Settings
from app.pipeline.knowledge import load_knowledge
from app.pipeline.run import Services, process_case
from app.platform.ai import build_llm, build_reader
from app.platform.queue import Consumer, Publisher, build_queue
from app.platform.storage import build_store
from app.platform.tracing import configure_langfuse, configure_tracing, shutdown_tracing, traced_case


class JsonFormatter(logging.Formatter):
    """One JSON object per line: App Service log stream and Log Analytics parse it."""

    def format(self, record: logging.LogRecord) -> str:
        out = {"level": record.levelname, "msg": record.getMessage(), "logger": record.name}
        for k in ("case_id", "route", "attempt", "duration_ms", "delivery_count"):
            if hasattr(record, k):
                out[k] = getattr(record, k)
        if record.exc_info:
            out["exception"] = self.formatException(record.exc_info)  # IDs only in messages: no PHI
        return json.dumps(out)


def configure_logging(level: str) -> None:
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(JsonFormatter())
    logging.basicConfig(level=level, handlers=[h], force=True)
    for noisy in ("azure", "httpx", "openai", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


@dataclass
class Runtime:
    services: Services
    publisher: Publisher
    consumer: Consumer | None
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    worker_task: asyncio.Task | None = None
    processed: int = 0
    failed: int = 0

    async def handle(self, msg, attempt: int) -> None:
        try:
            await traced_case(msg.case_id, attempt, lambda: process_case(self.services, msg.case_id, attempt))
            self.processed += 1
        except Exception:
            self.failed += 1
            raise

    def start_worker(self) -> None:
        if self.consumer and self.worker_task is None:
            self.worker_task = asyncio.create_task(self.consumer.run(self.handle, self.stop))

    async def recover_unfinished(self) -> int:
        from app.models import CaseMessage, Status

        pending = [c for c in await self.services.store.list_cases() if c.status in (Status.RECEIVED, Status.PROCESSING)]
        for c in pending:
            await self.publisher.send(CaseMessage(case_id=c.id))
        if pending:
            logging.getLogger(__name__).info("cases.recovered", extra={"count": len(pending)})
        return len(pending)

    async def close(self) -> None:
        self.stop.set()
        if self.worker_task:
            await asyncio.wait({self.worker_task}, timeout=10)
        await self.publisher.close()
        await self.services.store.close()
        shutdown_tracing()


async def build_runtime(settings: Settings, *, load_ai: bool = True) -> Runtime:
    configure_logging(settings.log_level)
    configure_tracing(settings)
    configure_langfuse(settings)
    llm = build_llm(settings)
    store = build_store(settings)
    publisher, consumer = build_queue(settings)
    knowledge = await load_knowledge(settings, llm) if load_ai else None
    if load_ai:
        from app.pipeline.redaction import configure_ner

        await asyncio.to_thread(configure_ner, settings.redaction_ner)  # load the model before the first case
    reader = build_reader(settings) if load_ai else None
    return Runtime(Services(settings, store, llm, reader, knowledge), publisher, consumer)
