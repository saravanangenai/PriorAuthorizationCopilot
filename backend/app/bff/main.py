"""Backend for frontend (BFF).

One App Service app serves both the React reviewer UI and the /api routes it
calls. App Service built-in auth (Easy Auth, Entra ID) signs users in and
keeps tokens server-side; the browser only holds an HttpOnly session cookie,
and every API call is same-origin. The BFF never calls AI services: it stores
uploads, queues them for the worker, and serves results and reviews.
"""

from __future__ import annotations

import io
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from app.auth import Role, User, current_user, require
from app.bootstrap import Runtime, build_runtime
from app.config import Settings, get_settings
from app.models import CaseMessage, CaseResult, CaseSummary, ReviewAction, ReviewRequest, Route, Status
from app.pipeline.redaction import RedactionResult

ALLOWED = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".tif": "image/tiff", ".tiff": "image/tiff", ".txt": "text/plain", ".md": "text/markdown"}
ANY = (Role.INTAKE, Role.NURSE, Role.ADMIN)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Locally (no Service Bus) the BFF also runs the pipeline in-process.
        local_worker = settings.run_worker_in_process and not settings.servicebus_namespace
        rt = await build_runtime(settings, load_ai=local_worker)
        if local_worker:
            rt.start_worker()
            # In-process queue lives in memory: after a restart (Cloud Run scale-down,
            # redeploy), re-queue cases that never finished. Steps are checkpointed,
            # so a re-run resumes instead of repeating work.
            await rt.recover_unfinished()
        app.state.rt = rt
        yield
        await rt.close()

    app = FastAPI(title="PA AI POC - BFF", version="0.1.0", lifespan=lifespan, docs_url="/api/docs", openapi_url="/api/openapi.json")

    app.dependency_overrides[get_settings] = lambda: settings  # auth uses this app's settings

    def rt(request: Request) -> Runtime:
        return request.app.state.rt

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers["x-content-type-options"] = "nosniff"
        resp.headers["referrer-policy"] = "no-referrer"
        resp.headers["strict-transport-security"] = "max-age=31536000"
        if request.url.path.startswith("/api"):
            resp.headers["cache-control"] = "no-store"
        return resp

    # ------------------------------------------------------------------- ops ----
    @app.get("/api/health", include_in_schema=False)
    async def health() -> dict:
        return {"status": "ok"}

    @app.get("/api/me")
    async def me(user: User = Depends(current_user)) -> dict:
        return {"name": user.name, "roles": sorted(user.roles), "mode": settings.auth_mode}

    # ---------------------------------------------------------------- intake ----
    @app.post("/api/cases", status_code=status.HTTP_202_ACCEPTED)
    async def upload(file: UploadFile = File(...), user: User = Depends(require(Role.INTAKE, Role.NURSE)), runtime: Runtime = Depends(rt)) -> dict:
        name = file.filename or "upload"
        ext = name[name.rfind(".") :].lower() if "." in name else ""
        if ext not in ALLOWED:
            raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, f"Allowed: {', '.join(sorted(ALLOWED))}")
        limit = settings.max_upload_mb * 1024 * 1024
        data = await file.read(limit + 1)
        if len(data) > limit:
            raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, f"Max {settings.max_upload_mb} MB")
        if ext == ".pdf":
            from pypdf import PdfReader

            try:
                if len(PdfReader(io.BytesIO(data)).pages) > settings.max_pages:
                    raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, f"Max {settings.max_pages} pages")
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "Unreadable PDF") from exc

        store = runtime.services.store
        case = CaseSummary(id=str(uuid.uuid4()), created_at=datetime.now(UTC), created_by=user.name, filename=name)
        case.set_urgency("standard")  # refined by the pipeline
        await store.put_blob(f"documents/{case.id}/original", data, ALLOWED[ext])
        await store.upsert_case(case)
        await store.audit(case.id, user.name, "case.received", {"filename": name, "bytes": len(data)})
        await runtime.publisher.send(CaseMessage(case_id=case.id))  # IDs only, no PHI
        return {"id": case.id, "status": case.status}

    # ----------------------------------------------------------------- queue ----
    @app.get("/api/cases")
    async def list_cases(status_: str | None = Query(None, alias="status"), user: User = Depends(require(*ANY)), runtime: Runtime = Depends(rt)) -> list[dict]:
        cases = await runtime.services.store.list_cases()
        if status_:
            cases = [c for c in cases if c.status == status_]
        order = {Status.READY: 0, Status.PROCESSING: 1, Status.RECEIVED: 1, Status.FAILED: 2, Status.DECIDED: 3}
        cases.sort(key=lambda c: (order[c.status], c.due_by or c.created_at))  # most urgent work first
        return [c.model_dump(mode="json") for c in cases[:500]]

    @app.post("/api/cases/{case_id}/claim")
    async def claim(case_id: str, user: User = Depends(require(Role.NURSE)), runtime: Runtime = Depends(rt)) -> dict:
        store = runtime.services.store
        case = await _get(store, case_id)
        if case.assigned_to and case.assigned_to != user.name:
            raise HTTPException(status.HTTP_409_CONFLICT, f"Already claimed by {case.assigned_to}")
        case.assigned_to = user.name
        await store.upsert_case(case)
        await store.audit(case_id, user.name, "case.claimed")
        return case.model_dump(mode="json")

    # ----------------------------------------------------------------- case ----
    @app.get("/api/cases/{case_id}")
    async def get_case(case_id: str, reveal: bool = False, user: User = Depends(require(*ANY)), runtime: Runtime = Depends(rt)) -> dict:
        store = runtime.services.store
        case = await _get(store, case_id)
        raw = await store.get_blob(f"cases/{case_id}/result.json")
        result = CaseResult.model_validate_json(raw) if raw else None
        if result and reveal:
            if not user.has(Role.NURSE):
                raise HTTPException(status.HTTP_403_FORBIDDEN, "Only nurses may view PHI")
            vault = await store.load_phi(case_id)
            r = RedactionResult(result.redacted_text, vault)
            result.redacted_text = r.restore(result.redacted_text)
            result.letter_draft = r.restore(result.letter_draft) if result.letter_draft else None
            await store.audit(case_id, user.name, "case.phi_viewed")
        return {"case": case.model_dump(mode="json"), "result": result.model_dump(mode="json") if result else None, "phi_revealed": bool(result and reveal), "audit": await store.verify_audit(case_id)}

    @app.get("/api/cases/{case_id}/document")
    async def document(case_id: str, user: User = Depends(require(Role.NURSE)), runtime: Runtime = Depends(rt)) -> Response:
        store = runtime.services.store
        case = await _get(store, case_id)
        data = await store.get_blob(f"documents/{case_id}/original")
        if data is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
        await store.audit(case_id, user.name, "document.viewed")
        ext = case.filename[case.filename.rfind(".") :].lower()
        return Response(data, media_type=ALLOWED.get(ext, "application/octet-stream"), headers={"content-disposition": "inline"})

    @app.post("/api/cases/{case_id}/review")
    async def review(case_id: str, body: ReviewRequest, user: User = Depends(require(Role.NURSE)), runtime: Runtime = Depends(rt)) -> dict:
        """A licensed clinician decides. The AI route is recorded beside the
        decision so the override rate can be monitored."""
        store = runtime.services.store
        case = await _get(store, case_id)
        if case.status != Status.READY:
            raise HTTPException(status.HTTP_409_CONFLICT, f"Case is {case.status}, not ready for review")
        agrees = {Route.CRITERIA_MET: ReviewAction.APPROVE, Route.MORE_INFO: ReviewAction.REQUEST_INFO, Route.CRITERIA_NOT_MET: ReviewAction.REFER_PHYSICIAN}
        override = agrees.get(case.route) != body.action
        case.status, case.decision, case.assigned_to = Status.DECIDED, body.action, user.name
        await store.upsert_case(case)
        await store.audit(case_id, user.name, "case.reviewed", {"action": body.action.value, "reason": body.reason, "ai_route": case.route.value if case.route else None, "override": override})
        return case.model_dump(mode="json")

    @app.get("/api/cases/{case_id}/audit")
    async def audit(case_id: str, user: User = Depends(require(Role.NURSE, Role.ADMIN)), runtime: Runtime = Depends(rt)) -> dict:
        store = runtime.services.store
        await _get(store, case_id)
        return {"events": await store.audit_log(case_id), "verify": await store.verify_audit(case_id)}

    @app.get("/api/metrics")
    async def metrics(user: User = Depends(require(Role.ADMIN)), runtime: Runtime = Depends(rt)) -> dict:
        cases = await runtime.services.store.list_cases()
        by_status: dict[str, int] = {}
        by_route: dict[str, int] = {}
        for c in cases:
            by_status[c.status] = by_status.get(c.status, 0) + 1
            if c.route:
                by_route[c.route] = by_route.get(c.route, 0) + 1
        agrees = {Route.CRITERIA_MET: ReviewAction.APPROVE, Route.MORE_INFO: ReviewAction.REQUEST_INFO, Route.CRITERIA_NOT_MET: ReviewAction.REFER_PHYSICIAN}
        decided = [c for c in cases if c.decision]
        overrides = sum(agrees.get(c.route) != c.decision for c in decided)
        return {"cases": len(cases), "by_status": by_status, "by_route": by_route, "decided": len(decided), "override_rate": round(overrides / len(decided), 3) if decided else None}

    # ----------------------------------------------------------- React SPA ----
    static = settings.static_dir
    if (static / "assets").exists():
        app.mount("/assets", StaticFiles(directory=static / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str) -> Response:
        if path.startswith("api/"):
            return JSONResponse({"detail": "Not found"}, status_code=404)
        index = static / "index.html"
        if not index.exists():
            return JSONResponse({"detail": "Frontend not built. Run npm run build in frontend/."}, status_code=503)
        return FileResponse(index, headers={"cache-control": "no-cache"})

    return app


async def _get(store, case_id: str) -> CaseSummary:
    case = await store.get_case(case_id)
    if case is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Case not found")
    return case


app = create_app()
