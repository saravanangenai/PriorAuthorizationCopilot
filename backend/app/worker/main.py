"""Worker: the second App Service app on the same plan, same code.

App Service expects every app to answer HTTP, so the worker is a tiny FastAPI
app whose only route is /health; the real work is a background task that
consumes the Service Bus queue and runs the pipeline. "Always On" keeps it
running; the health check restarts it if the consumer stops.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app.bootstrap import build_runtime
from app.config import get_settings


@asynccontextmanager
async def lifespan(app: FastAPI):
    rt = await build_runtime(get_settings())
    rt.start_worker()
    app.state.rt = rt
    yield
    await rt.close()


app = FastAPI(title="PA AI POC - worker", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/health")
async def health() -> JSONResponse:
    rt = app.state.rt
    task = rt.worker_task
    alive = task is not None and not task.done()
    body = {"consumer_running": alive, "processed": rt.processed, "failed": rt.failed}
    if task is not None and task.done() and task.exception():
        body["error"] = type(task.exception()).__name__
    return JSONResponse(body, status_code=200 if alive else 503)
