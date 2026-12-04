"""The worker's pipeline: a fixed sequence of idempotent, checkpointed steps.

parse -> redact -> intake (rules first, LLM fallback) -> eligibility ->
retrieve -> evidence -> criteria -> route -> letter -> ready

Each step saves its output to Blob (cases/{id}/steps/{step}.json). A retried
message skips completed steps, so model calls are not repeated.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass

from app.config import Settings
from app.models import CaseResult, Route, Status
from app.pipeline import criteria as crit
from app.pipeline.intake_rules import RulesIntakeExtractor
from app.pipeline.knowledge import Knowledge
from app.pipeline.redaction import redact
from app.platform.ai import LLM, DocReader
from app.platform.storage import Store

logger = logging.getLogger(__name__)
MEMBER_TOKEN = re.compile(r"(?:Member\s*ID|CIN|Subscriber\s*ID)[)\]:#\s|*]*(<MEMBER_ID_\d+>)", re.I)


@dataclass
class Services:
    settings: Settings
    store: Store
    llm: LLM
    reader: DocReader
    knowledge: Knowledge


class Checkpoints:
    def __init__(self, store: Store, case_id: str) -> None:
        self.store, self.case_id = store, case_id

    async def get(self, step: str) -> dict | None:
        raw = await self.store.get_blob(f"cases/{self.case_id}/steps/{step}.json")
        return json.loads(raw) if raw else None

    async def put(self, step: str, data: dict) -> dict:
        await self.store.put_blob(f"cases/{self.case_id}/steps/{step}.json", json.dumps(data).encode(), "application/json")
        return data


def _service_category(guideline_id: str | None) -> str | None:
    return {"mri-lumbar-spine": "Imaging", "power-wheelchair": "DME", "outpatient-physical-therapy": "Therapy"}.get(guideline_id or "")


async def process_case(svc: Services, case_id: str, attempt: int) -> CaseResult:
    started = time.perf_counter()
    store, kn, s = svc.store, svc.knowledge, svc.settings
    case = await store.get_case(case_id)
    if case is None:
        raise ValueError(f"Unknown case {case_id}")
    if case.status in (Status.READY, Status.DECIDED):
        return CaseResult.model_validate_json(await store.get_blob(f"cases/{case_id}/result.json"))  # duplicate delivery

    case.status = Status.PROCESSING
    await store.upsert_case(case)
    cp = Checkpoints(store, case_id)

    try:
        # 1. Parse (Document Intelligence)
        parsed = await cp.get("parse")
        if parsed is None:
            data = await store.get_blob(f"documents/{case_id}/original")
            doc = await svc.reader.read(data, "", case.filename)
            if doc.pages > s.max_pages:
                raise ValueError(f"Too many pages: {doc.pages}")
            parsed = await cp.put("parse", {"markdown": doc.markdown, "pages": doc.pages, "ocr_confidence": doc.ocr_confidence, "model": doc.model})

        # 2. Redact PHI; the token map goes to the PHI vault
        red = await cp.get("redact")
        if red is None:
            r = await asyncio.to_thread(redact, parsed["markdown"])  # NER is CPU-bound
            await store.save_phi(case_id, r.mapping)
            red = await cp.put("redact", {"text": r.text, "counts": r.counts})
        notes = red["text"]

        # 3. Intake: rules first, LLM only for what the rules could not find
        intake = await cp.get("intake")
        if intake is None:
            rules = RulesIntakeExtractor().extract(notes)
            fields = {
                "requested_service": rules.requested_service.value if rules.requested_service else None,
                "cpt_codes": [f.value for f in rules.cpt_codes],
                "icd10_codes": [f.value for f in rules.icd10_codes],
                "ordering_npi": rules.ordering_npi.value if rules.ordering_npi else None,
                "urgency": rules.urgency.value if rules.urgency else None,
            }
            method, llm_trace = "rules", None
            if rules.needs_llm_fallback:
                p = kn.prompts["intake_fallback"]
                res = await svc.llm.json(p.system, p.user.replace("{document}", notes), task="intake_fallback")
                for k, v in res.data.items():
                    if k in fields and not fields[k] and v:
                        fields[k] = v
                method = "rules+llm"
                llm_trace = {"prompt": p.ref, "model": res.model, "tokens": res.prompt_tokens + res.completion_tokens, "latency_ms": res.latency_ms}
            m = MEMBER_TOKEN.search(notes)
            intake = await cp.put(
                "intake",
                {
                    "doc_type": rules.doc_type,
                    "fields": fields,
                    "member_token": m.group(1) if m else None,
                    "flags": rules.flags,
                    "missing": [k for k in rules.missing if not fields.get(k)],
                    "method": method,
                    "llm": llm_trace,
                },
            )
        fields = intake["fields"]
        cpt = fields.get("cpt_codes") or []

        # 4. Eligibility: resolve the member token inside the worker only
        vault = await store.load_phi(case_id)
        eligibility = kn.eligibility.check(vault.get(intake["member_token"] or ""))

        # 5-7. Retrieve policy, find evidence, evaluate criteria
        guideline = next((g for g in kn.guidelines if g.covers(cpt)), None)
        query = " ".join(filter(None, [fields.get("requested_service"), " ".join(cpt)]))
        citations = await kn.index.search(query or notes[:500], cpt, s.rag_top_k) if cpt else []
        results, ev_trace = [], None
        if guideline and intake["doc_type"] == "pa_request" and eligibility.get("status") == "active":
            ev = await cp.get("evidence")
            if ev is None:
                p = kn.prompts["evidence"]
                findings, res = await crit.find_evidence(svc.llm, p, guideline, notes)
                ev = await cp.put("evidence", {"findings": findings, "trace": {"prompt": p.ref, "model": res.model, "tokens": res.prompt_tokens + res.completion_tokens, "latency_ms": res.latency_ms}})
            results = crit.evaluate(guideline, ev["findings"], notes, citations)
            ev_trace = ev["trace"]

        # 8-9. Route (code only, no deny) and draft letter
        route, reasons = crit.route(eligibility, intake["doc_type"], guideline, citations, results, intake["missing"])
        letter = crit.draft_letter(route, fields.get("requested_service"), cpt, results)

        result = CaseResult(
            case_id=case_id,
            pages=parsed["pages"],
            ocr_confidence=parsed["ocr_confidence"],
            redacted_text=notes,
            redaction_counts=red["counts"],
            extraction=fields,
            extraction_method=intake["method"],
            eligibility=eligibility,
            guideline={"id": guideline.id, "version": guideline.version, "policy_id": guideline.policy_id} if guideline else None,
            criteria=results,
            citations=citations,
            route=route,
            route_reasons=reasons,
            letter_draft=letter,
            flags=intake["flags"] + (["low_ocr_confidence"] if (parsed["ocr_confidence"] or 1) < 0.9 else []),
            trace={
                "document_model": parsed["model"],
                "intake": intake["llm"],
                "evidence": ev_trace,
                "index_version": kn.index.version,
                "guideline": f"{guideline.id}@v{guideline.version}" if guideline else None,
                "attempt": attempt,
                "duration_ms": int((time.perf_counter() - started) * 1000),
            },
        )
        await store.put_blob(f"cases/{case_id}/result.json", result.model_dump_json().encode(), "application/json")

        case.status = Status.READY
        case.route = route
        case.set_urgency(fields.get("urgency"), awaiting_info=route == Route.MORE_INFO)
        case.service = fields.get("requested_service")
        case.service_category = _service_category(guideline.id if guideline else None)
        case.error = None
        await store.upsert_case(case)
        await store.audit(
            case_id,
            "worker",
            "case.ready",
            {"route": route.value, "prompts": [t["prompt"] for t in (intake["llm"], ev_trace) if t], "guideline": result.trace["guideline"], "index_version": kn.index.version, "attempt": attempt},
        )
        logger.info("case.ready", extra={"case_id": case_id, "route": route.value, "duration_ms": result.trace["duration_ms"]})
        return result

    except Exception as exc:
        if attempt >= s.queue_max_delivery:  # last try: hand the case to a person, then let it dead-letter
            case.status, case.route, case.error = Status.FAILED, Route.INTAKE_STAFF, type(exc).__name__
            await store.upsert_case(case)
            await store.audit(case_id, "worker", "case.failed", {"error": type(exc).__name__, "attempt": attempt})
        raise
